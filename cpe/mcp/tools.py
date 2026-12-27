"""Structured MCP equivalents of the workspace, import and export actions."""

from __future__ import annotations

import copy
from collections.abc import Callable
from functools import partial
from threading import Event
from typing import Annotated, Any, Literal

import anyio
from mcp.server import MCPServer
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from cpe.gui.compare import MAX_COMPARE_CANDIDATES, MIN_COMPARE_CANDIDATES
from cpe.gui.local_context import DEFAULT_LOCAL_CONTEXT_RADIUS
from cpe.gui.sort_scope import SortOrder
from cpe.local.import_providers import PreviewProvider
from cpe.mcp import comparison
from cpe.mcp.comparison import Witness
from cpe.mcp.disclosure import DisclosurePolicy
from cpe.mcp.response import (
    RESPONSE_LIMIT,
    response_limit_error,
    wire_fragment_size,
    wire_size,
)
from cpe.mcp.server import _result, _search_call
from cpe.mcp.service import SearchService
from cpe.mcp.workspace import Workspace

PageSize = Annotated[int, Field(strict=True, ge=1, le=100)]
Start = Annotated[int, Field(strict=True, ge=0)]
Sort = SortOrder
# Pair slot lengths: the DSL requires 1 <= min <= max (cpe.match.dsl R6) and
# the CLI's --a/--b accept at most six digits per bound (cpe.cli _pair). A wider
# schema lets MCP run a pair search the CLI refuses.
SlotBound = Annotated[int, Field(strict=True, ge=1, le=999_999)]
# Two sides of 10,000 four-byte characters, sent as text and as structured
# content, stay within RESPONSE_LIMIT beside an ordinary matched passage.
ContextChars = Annotated[int, Field(strict=True, ge=0, le=10_000)]
Witnesses = Annotated[
    list[Witness],
    Field(min_length=MIN_COMPARE_CANDIDATES, max_length=MAX_COMPARE_CANDIDATES),
]
BUDGET = RESPONSE_LIMIT


def _size(value: Any) -> int:
    return wire_size(value)


def bounded(payload: dict[str, Any]) -> dict[str, Any]:
    size = _size(payload)
    if size <= BUDGET:
        return payload
    return response_limit_error(payload, size=size, limit=BUDGET)


def _over_limit(result: CallToolResult) -> bool:
    """Whether present() replaced the whole payload with a response_limit error."""
    content = result.structured_content
    return isinstance(content, dict) and content.get("error") == "response_limit"


def _present_sources(
    results: list[dict[str, Any]],
    present: Callable[[dict[str, Any]], CallToolResult],
    present_page: Callable[[dict[str, Any]], CallToolResult],
) -> CallToolResult:
    # Judge the combined budget after projection because it may withhold text.
    full = present_page({"results": results})
    if not _over_limit(full):
        return full

    def first_page(result: dict[str, Any]) -> dict[str, bool]:
        return {
            "first_page_omitted": "search_id" in result,
            "retrieve_first_page_with_empty_cursor": "search_id" in result,
        }

    metadata = present(
        {
            "results": [
                {
                    key: value
                    for key, value in result.items()
                    if key not in {"rows", "omitted", "warnings"}
                }
                | first_page(result)
                for result in results
            ]
        }
    )
    if not _over_limit(metadata):
        return metadata
    return present(
        {
            "results": [
                {
                    key: result[key]
                    for key in ("source_id", "search_id", "error")
                    if key in result
                }
                | first_page(result)
                for result in results
            ],
            "panel_metadata_omitted": True,
        }
    )


def source_page(
    sources: list[dict[str, Any]],
    context: dict[str, Any],
    policy: DisclosurePolicy,
    compact: bool,
    start: int,
    page_size: int | None,
) -> dict[str, Any]:
    """Bound the projected window, including per-source grants and shared terms."""
    limit = page_size or 100
    projected: dict[str, Any] = {
        "sources": [
            {**source, "disclosure": policy.describe(source["id"], compact=compact)}
            for source in sources[start : start + limit]
        ],
        "research_context": context,
    }
    if compact:
        projected["disclosure_defaults"] = policy.disclosure_defaults()
    if (
        not start
        and page_size is None
        and len(sources) <= limit
        and _size(projected) <= BUDGET
    ):
        return projected
    return _page_items(projected, "sources", start, limit, BUDGET, len(sources), start)


def page(
    payload: dict[str, Any],
    start: int,
    limit: int,
    *,
    budget: int = BUDGET,
    project: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Page collected catalog/preview metadata without fetching provider pages."""
    if project is not None:
        # History may contain source slices. Redact the requested window
        # before sizing it, retaining absolute offsets into the full list.
        books = payload["books"]
        payload = project({**payload, "books": books[start : start + limit]})
        return _page_items(payload, "books", start, limit, budget, len(books), start)
    if "error" in payload:
        return copy.deepcopy(payload)
    if isinstance(payload.get("answer"), dict):
        outer = {name: value for name, value in payload.items() if name != "answer"}
        overhead = max(0, _size({**outer, "answer": {}}) - _size({})) + 2
        paged_answer = page(
            payload["answer"], start, limit, budget=max(0, budget - overhead)
        )
        assembled = {**outer, "answer": paged_answer}
        return bounded(assembled) if budget == BUDGET else assembled
    key = next(
        (
            name
            for name in (
                "items",
                "databases",
                "books",
                "datasets",
                "sections",
                "units",
                "sites",
            )
            if isinstance(payload.get(name), list)
        ),
        None,
    )
    if (
        key is None
        and isinstance(payload.get("batch"), dict)
        and isinstance(payload["batch"].get("items"), list)
    ):
        outer = {name: value for name, value in payload.items() if name != "batch"}
        overhead = max(0, _size({**outer, "batch": {}}) - _size({})) + 2
        paged_batch = page(
            payload["batch"], start, limit, budget=max(0, budget - overhead)
        )
        assembled = {**outer, "batch": paged_batch}
        return bounded(assembled) if budget == BUDGET else assembled
    if key is None:
        return copy.deepcopy(bounded(payload) if budget == BUDGET else payload)
    return _page_items(payload, key, start, limit, budget, len(payload[key]), 0)


def _page_items(
    payload: dict[str, Any],
    key: str,
    start: int,
    limit: int,
    budget: int,
    total: int,
    offset: int,
) -> dict[str, Any]:
    items = payload[key]
    answer = {
        name: copy.deepcopy(value) for name, value in payload.items() if name != key
    }
    answer.update({key: [], "collected_count": total, "start": start, "omitted": []})
    index = start
    running_size = _size({**answer, "next_start": None})
    while index < total and index - start < limit:
        candidate_next = index + 1 if index + 1 < total else None
        next_delta = 0 if candidate_next is None else 2 * (len(str(candidate_next)) - 4)
        sep_bytes = 2 if answer[key] else 0
        item_bytes = wire_fragment_size(items[index - offset])
        if running_size + sep_bytes + item_bytes + next_delta > budget:
            if answer[key] or answer["omitted"]:
                break
            omitted_entry = {"index": index, "reason": "item_too_large"}
            omitted_sep = 2 if answer["omitted"] else 0
            running_size += omitted_sep + wire_fragment_size(omitted_entry)
            answer["omitted"].append(omitted_entry)
        else:
            running_size += sep_bytes + item_bytes
            answer[key].append(copy.deepcopy(items[index - offset]))
        index += 1
    answer["next_start"] = index if index < total else None
    while answer[key] and _size(answer) > budget:
        answer[key].pop()
        index -= 1
        answer["next_start"] = index if index < total else None
    return bounded(answer) if budget == BUDGET else answer


async def call(function: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    # Mutations finish their existing atomic core operation even if the client
    # disconnects. Search/download cancellation has separate explicit checkpoints.
    return await anyio.to_thread.run_sync(partial(function, *args, **kwargs))


def register(
    server: MCPServer[Any],
    service: SearchService,
    workspace: Workspace,
    *,
    present: Callable[[dict[str, Any]], CallToolResult] = _result,
    present_page: Callable[[dict[str, Any]], CallToolResult] | None = None,
    present_compact: Callable[[dict[str, Any]], CallToolResult] | None = None,
    present_compact_page: Callable[[dict[str, Any]], CallToolResult] | None = None,
) -> None:
    """Register the workspace tools.

    ``present_page`` and ``present_compact_page`` present payloads whose rows
    SearchService built for this call alone (server.create_server); they
    default to ``present`` and ``present_compact``.
    """
    if present_page is None:
        present_page = present
    if present_compact is None:
        present_compact = present
    if present_compact_page is None:
        present_compact_page = present_compact
    read = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    mutate = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )
    # Publishing a snapshot is not read-only: each call adds a new search_id and
    # SnapshotStore.publish may evict the least recently used retained
    # snapshot. No file or library changes.
    snapshot = mutate
    # commit writes reviewed units into the active library, report writes a
    # file, discard drops a pending preview: not additive-only.
    import_review = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    # clear and clear_all retire snapshots the client asked to discard; their
    # search_ids stop working. Annotations are per tool, so list and cancel in the
    # same tool carry the hint too.
    search_admin = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
    download = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
    export = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )

    async def respond(
        payload: dict[str, Any],
        prepare: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> CallToolResult:
        return await anyio.to_thread.run_sync(
            lambda: present(prepare(payload) if prepare is not None else payload)
        )

    @server.tool(annotations=read)
    async def get_workspace() -> CallToolResult:
        """Read the build commit, libraries, search settings and host capabilities.

        Source-text characters never follow interface language. Host read/write
        roots and enabled imports are capabilities, not new permissions requested
        by a tool. CTP credentials are never returned.
        """
        return await respond(await call(workspace.describe))

    @server.tool(annotations=read)
    async def find_work_sources(
        query: str = "", start: Start = 0, page_size: PageSize = 20
    ) -> CallToolResult:
        """Find which source or import holds a work, by title. No network access.

        Use the title in traditional characters, Korean or romanization. A
        simplified Chinese title usually matches nothing. Each online entry gives
        the source_id and options to pass to search_pattern and whether the host
        enabled that source. releases name the identifier for
        import_remote_release. An empty query lists the whole guide. It covers
        selected works only: never report a work as unavailable because this guide
        does not list it.
        """
        from cpe.mcp.work_finder import find_works

        return await respond(
            await call(find_works, query, service.registry.enabled),
            partial(page, start=start, limit=page_size),
        )

    @server.tool(annotations=mutate)
    async def manage_library(
        action: Literal["list", "open", "load", "reload", "activate", "remove"],
        source_id: Literal["local", "local2", "local3", "local4"] = "local",
        path: str = "",
    ) -> CallToolResult:
        """Manage the GUI-equivalent local slots within host-selected read roots.

        open assigns a folder; reload reads changes; activate chooses the import
        destination. remove detaches a slot without deleting user files. Existing
        search IDs remain immutable snapshots of their submitted searches.
        """
        return await respond(
            await call(workspace.manage_library, action, source_id, path)
        )

    @server.tool(annotations=mutate)
    async def configure_workspace(
        sources: list[str] | None = None,
        source_options: dict[str, str] | None = None,
        sort: Sort | None = None,
        language: Literal["ko", "ja", "zh-Hans", "zh-Hant", "vi", "en"] | None = None,
        normalization: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Set up to four sources, provider filters, sorting or core normalization.

        source_options replaces saved filters. Keys are historydb_site,
        nahf_item, ships_database, kyudb_collection
        (GMS, GDS, GAE, MGO, ILS or NGK), sinoryukyu_collection (all or
        exclude_rekidai), ryuoki_collection (01 or 05) and
        sinicacorp_collection (akiwi or dkiwi). Use an empty string
        to clear a filter. Normalization
        uses existing variation_selectors/whitespace/line_breaks keep/delete,
        notes barrier/join, paired note/annotation markers and researcher-supplied
        variants {id,version,map}. Apply only researcher-selected rules; never
        infer classical variant mappings or boundaries from modern Chinese.
        Settings belong to this MCP workspace, not the GUI profile.
        """
        answer = await call(
            workspace.configure,
            sources=sources,
            source_options=source_options,
            sort=sort,
            language=language,
            normalization=normalization,
        )
        return await respond(answer)

    @server.tool(annotations=download)
    async def get_source_catalog(
        source_id: str,
        site: str = "",
        start: Start = 0,
        page_size: PageSize = 20,
        catalog_id: str = "",
        refresh: bool = False,
    ) -> CallToolResult:
        """Read DocuSky, HistoryDB, NAHF, SHIPS, Kyujanggak, Sino-Ryukyu, Ryuoki/Sinica.

        Network catalogs require host source opt-in and use the persistent source
        client cap. start pages this returned catalog, not source search results.
        Pass a SHIPS item ID as options.ships_database when searching that source.
        Pass a HistoryDB era ID as options.historydb_site (default: joseon).
        For kyudb pass one item ID as options.kyudb_collection. The default is GMS.
        For sinoryukyu use options.sinoryukyu_collection (all or exclude_rekidai).
        For ryuoki use options.ryuoki_collection (01 or 05). The default is 01.
        For sinicacorp use options.sinicacorp_collection (akiwi or dkiwi).
        Use only public keywords on itkc, csid, sinoryukyu and huidian (plain HTTP).
        """
        return await respond(
            await call(
                workspace.cached_catalog,
                "source",
                source_id,
                site,
                catalog_id=catalog_id,
                refresh=refresh,
                window=(start, page_size),
            ),
        )

    @server.tool(annotations=download)
    async def search_sources(
        source_ids: list[str] | None = None,
        mode: Literal["pair", "words"] = "pair",
        first: str = "",
        second: str = "",
        query: str = "",
        options: dict[str, str] | None = None,
        sort: Sort | None = None,
        page_size: PageSize = 20,
        sort_received: bool = False,
        compact: bool = False,
    ) -> CallToolResult:
        """Search up to four selected local/online sources as separate result panels.

        Check the selected sources before sending. Use only public keywords for
        itkc, csid, sinoryukyu and huidian. They send queries and results over
        plain HTTP.

        Omitting source_ids uses workspace selection. Each successful panel has
        its own search_id and source limits. If the combined response cannot fit,
        panel metadata remains and cursor="" retrieves its first page separately;
        if even that cannot fit, each panel keeps only source_id and search_id
        (or error) and panel_metadata_omitted is true.
        Navigation-only HistoryDB, SHIPS, Digital Engishiki, Jicheng and AKS
        Manuscript Archive panels have no claimed hit count.
        sort applies to each panel as in search_pattern; read each sort_scope.
        compact=true shares repeated evidence descriptions within each panel.
        """
        default_sources, default_options, default_sort = await anyio.to_thread.run_sync(
            workspace.search_defaults
        )
        sources = (
            [source.strip() for source in source_ids]
            if source_ids is not None
            else default_sources
        )
        if (
            not 1 <= len(sources) <= 4
            or len(set(sources)) != len(sources)
            or sum(
                source == "docusky" or source.startswith("docusky:")
                for source in sources
            )
            > 1
        ):
            return present({"error": "bad_sources"})
        answers = await _search_call(
            service,
            partial(
                service.search_sources,
                sources,
                mode=mode,
                first=first,
                second=second,
                query=query,
                page_size=page_size,
                options={**default_options, **(options or {})},
                sort=sort or default_sort,
                sort_received=sort_received,
            ),
        )
        results = [
            {"source_id": source, **answer}
            for source, answer in zip(sources, answers, strict=True)
        ]
        return await anyio.to_thread.run_sync(
            _present_sources,
            results,
            present,
            present_compact_page if compact else present_page,
        )

    @server.tool(annotations=download)
    async def continue_docusky_search(
        search_id: str, page_size: PageSize = 20, compact: bool = False
    ) -> CallToolResult:
        """Request the next DocuSky page of a search, one provider request per call.

        Call it only when the researcher wants more than the received records, not
        to collect a database. It works while continuation.has_more is true:
        reviewed databases allow up to 5 pages in total, unreviewed ones only
        page 1. The answer is a new search_id with the earlier rows and the added
        ones. Row ids of the earlier rows stay the same. Other sources return
        continuation_unsupported.
        """
        return await anyio.to_thread.run_sync(
            present_compact_page if compact else present_page,
            await _search_call(
                service, partial(service.continue_docusky_search, search_id, page_size)
            ),
        )

    @server.tool(annotations=snapshot)
    async def reorder_search(
        search_id: str,
        sort: Sort = "source",
        page_size: PageSize = 20,
        sort_received: bool = False,
        compact: bool = False,
    ) -> CallToolResult:
        """Create a separately paged source/era-sorted snapshot without re-searching.

        Online rows keep provider order unless sort_received=true sorts only the
        received sample; a CBETA/Sillok server order is never reversed locally.
        compact=true shares repeated evidence descriptions in row_defaults.
        """
        return await anyio.to_thread.run_sync(
            lambda: (present_compact_page if compact else present_page)(
                service.reorder(search_id, sort, page_size, sort_received)
            )
        )

    @server.tool(annotations=search_admin)
    async def manage_searches(
        action: Literal["list", "cancel", "clear", "clear_all"],
        search_id: str = "",
        operation_id: str = "",
    ) -> CallToolResult:
        """Inspect, stop or clear search results without deleting research files.

        cancel frees the foreground slot; a retiring worker cannot publish or
        release a newer operation's guard. At most four workers may be in flight.
        operation_id can restrict cancellation to the operation previously seen.
        clear/clear_all retire saved snapshots. Staged ITKC uses itkc_search.
        """
        return await respond(
            await call(service.manage_searches, action, search_id, operation_id)
        )

    @server.tool(annotations=snapshot)
    async def search_dsl(
        source_id: Literal["local", "local2", "local3", "local4"] = "local",
        expression: str = "",
        pattern_file: str = "",
        sort: Sort | None = None,
        page_size: PageSize = 20,
        compact: bool = False,
    ) -> CallToolResult:
        """Search a local library using the existing full pattern DSL/TOML parser.

        Supply exactly one inline expression or a host-allowed pattern_file path.
        For multi-pattern files, pattern_number is the one-based file order,
        including entries with no hits, even when text is withheld.
        Patterns must come from the researcher, with research provenance; never
        invent classical examples or grammatical rules. Core evidence/positions
        are preserved in record. This is not a remote-provider DSL query.
        compact=true shares repeated evidence descriptions in row_defaults.
        """
        _, _, default_sort = await anyio.to_thread.run_sync(workspace.search_defaults)
        return await anyio.to_thread.run_sync(
            present_compact_page if compact else present_page,
            await _search_call(
                service,
                partial(
                    workspace.search_dsl,
                    service=service,
                    source_id=source_id,
                    expression=expression,
                    pattern_file=pattern_file,
                    sort=sort or default_sort,
                    page_size=page_size,
                ),
            ),
        )

    @server.tool(annotations=download)
    async def itkc_search(
        action: Literal["start", "advance", "page", "status", "cancel", "clear"],
        mode: Literal["pair", "words"] = "pair",
        first: str = "",
        second: str = "",
        query: str = "",
        job_id: str = "",
        revision: Start = 0,
        group: Literal["likely", "less"] = "likely",
        start: Start = 0,
        sort: Sort | None = None,
        page_size: PageSize = 20,
        sort_received: bool = False,
        compact: bool = False,
    ) -> CallToolResult:
        """Use staged ITKC search: one collection batch per explicit advance.

        start reads the first collection. advance reads exactly the next of the
        three bounded first-page collections; it never claims an exhaustive
        provider search. page reads an immutable revision without network. Keep
        job_id/revision/group and inspect state, counts and source limits.
        status/cancel remain available while a batch is in flight. Pages keep
        provider order unless sort_received=true sorts only the collected rows.
        compact=true shares repeated evidence descriptions in row_defaults.
        """
        _, _, default_sort = await anyio.to_thread.run_sync(workspace.search_defaults)
        run = partial(
            workspace.itkc_search,
            action=action,
            request={"mode": mode, "first": first, "second": second, "query": query},
            job_id=job_id,
            revision=revision,
            group=group,
            start=start,
            sort=sort or default_sort,
            sort_received=sort_received,
            page_size=page_size,
            service=service,
        )
        answer = (
            await _search_call(service, run)
            if action in {"start", "advance"}
            else await call(run)
        )
        if compact:
            return await anyio.to_thread.run_sync(present_compact, answer)
        return await respond(answer)

    @server.tool(annotations=download)
    async def get_import_catalog(
        provider: Literal["portal", "rise"],
        provider_page: Annotated[int, Field(strict=True, ge=1)] = 1,
        resource_id: str = "",
        start: Start = 0,
        page_size: PageSize = 20,
        catalog_id: str = "",
        refresh: bool = False,
    ) -> CallToolResult:
        """List supported public datasets or RISE books/sections for selected import.

        RISE needs host import opt-in. provider_page explicitly fetches a provider
        page; start/page_size only page the collected response metadata.
        """
        return await respond(
            await call(
                workspace.cached_catalog,
                "import",
                provider,
                provider_page=provider_page,
                resource_id=resource_id,
                catalog_id=catalog_id,
                refresh=refresh,
                window=(start, page_size),
            ),
        )

    @server.tool(annotations=mutate)
    async def import_local_release(
        path: str, batch: bool = False, background: bool = False
    ) -> CallToolResult:
        """Import an approved release ZIP/XML or directory into the active folder.

        Requires a host write root. batch uses the existing per-file validation,
        source IDs, collision/idempotency rules, locks, reports and recovery paths.
        It does not delete source files or replace a library on conversion failure.
        With background=True, returns a job ID and releases the workspace lock while
        importing; poll or cancel via manage_import(progress/cancel, job_id=...).
        """
        return await respond(
            await call(workspace.import_local, path, batch=batch, background=background)
        )

    @server.tool(annotations=download)
    async def import_remote_release(
        provider: Literal["portal", "ctp"],
        identifier: str,
        background: bool = False,
    ) -> CallToolResult:
        """Download/import a listed portal release ID or a validated CTP work address.

        Requires provider import opt-in and an active host-writable folder. CTP
        credentials come only from host environment, never tool arguments. The
        existing importer keeps source/edition/evidence and provider safeguards.
        With background=True (portal only), returns a job ID for non-blocking
        manage_import(progress/cancel, job_id=...).
        """
        return await respond(
            await call(
                workspace.import_remote, provider, identifier, background=background
            )
        )

    @server.tool(annotations=download)
    async def preview_import(
        provider: PreviewProvider,
        address: str,
        revision: str = "",
    ) -> CallToolResult:
        """Start a cancellable preview for selected original-text import.

        Each provider requires host import opt-in. Gutenberg/NDL/RISE use
        provider addresses. CBETA, NIKH-partial, Dunhuang, DMCT and shijing-net
        use one local XML file under a read root. Dunhuang accepts an unchanged
        manuscript file from Zenodo 1133490 and returns discontinuous witness
        fragments. DMCT accepts CC BY-SA 4.0 witnesses from Ghent University /
        DILA (publicationStmt) while rejecting Zutang_ji_xmls.zip
        (CC BY-NC-ND 4.0), XInclude wrappers, and the 40 Zenodo 1133490
        blocklist filenames. shijing-net accepts Maoshi Zhengyi
        TEI P5 XML (212 of 305 poems, CC-BY-SA-4.0) with separated poem,
        preface and commentary layers.
        A job ID is not a preview token; poll manage_import(progress) until done.
        Previewing never confirms original-vs-translation review or imports text.
        """
        return await respond(
            await call(workspace.preview_import, provider, address, revision)
        )

    @server.tool(annotations=import_review)
    async def manage_import(
        action: Literal[
            "progress", "cancel", "unit", "discard", "history", "report", "commit"
        ],
        token: str = "",
        unit_id: str = "",
        job_id: str = "",
        kind: Literal["auto", "external", "release"] = "auto",
        selected: list[str] | None = None,
        edition: str = "",
        researcher_confirmed: bool = False,
        start: Start = 0,
        page_size: PageSize = 20,
        text_start: Start = 0,
        text_characters: Annotated[int, Field(strict=True, ge=1, le=20000)] = 4000,
    ) -> CallToolResult:
        """Read or cancel imports, save a report or commit reviewed units.

        Set researcher_confirmed=True only after the researcher explicitly
        confirms reviewing these selected units as originals, not translations.
        AI classification alone is not human review. edition must be provided
        from the source/researcher. commit/report require a host write root.
        unit returns a raw-text chunk with explicit code-point chunk offsets;
        it does not infer source sentence boundaries or reconstruct missing text.
        start/page_size page preview/history metadata without new downloads.
        progress/cancel support both external preview jobs and background release
        jobs (kind="auto" resolves tracked release job IDs automatically).
        """
        answer = await call(
            workspace.import_action,
            action,
            token=token,
            unit_id=unit_id,
            job_id=job_id,
            kind=kind,
            selected=selected,
            edition=edition,
            researcher_confirmed=researcher_confirmed,
            history_window=(start, page_size),
        )
        if action == "history":
            return await respond(answer)
        if isinstance(answer.get("text"), str):
            text = answer["text"]
            clamped_start = min(text_start, len(text))
            end = min(len(text), clamped_start + text_characters)
            answer = {
                **answer,
                "text": text[clamped_start:end],
                "chunk_start": clamped_start,
                "next_text_start": end if end < len(text) else None,
                "total_characters": len(text),
            }
        return await respond(answer, partial(page, start=start, limit=page_size))

    @server.tool(annotations=read)
    async def read_local_context(
        search_id: str,
        row_id: str,
        before_chars: ContextChars = DEFAULT_LOCAL_CONTEXT_RADIUS,
        after_chars: ContextChars = DEFAULT_LOCAL_CONTEXT_RADIUS,
    ) -> CallToolResult:
        """Read more of the original text around one local search result.

        row_id is the id of a row in that search. The text is returned verbatim,
        with positions in the source file, and requires the source-text grant of
        the local slot. Online results have no longer text to read: open their
        link instead. local_context_stale means the file changed after the search.
        Search again.
        """
        return await respond(
            await call(
                workspace.read_local_context,
                service,
                search_id,
                row_id,
                before_chars,
                after_chars,
            )
        )

    async def compared(function: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        # The alignment runs in worker processes for long texts. A cancelled
        # request must stop them instead of leaving them to finish.
        cancel = Event()
        try:
            answer: dict[str, Any] = await anyio.to_thread.run_sync(
                partial(function, workspace, service, *args, cancel=cancel, **kwargs),
                abandon_on_cancel=True,
            )
        except BaseException:
            cancel.set()
            raise
        return answer

    @server.tool(annotations=read)
    async def compare_texts(
        witnesses: Witnesses,
        ignore_punctuation: bool = False,
        group_variants: bool = False,
        variant_table: str = "",
        start: Start = 0,
        page_size: PageSize = 50,
    ) -> CallToolResult:
        """Compare 2 to 4 texts character by character against the first one.

        Give each witness as search_id and row_id of a search result, or as text
        of your own (up to 20,000 characters). Results can come from different
        searches and sources, and each source needs its source-text grant. sites
        lists every difference with its position in the base and the reading of
        each witness: diff, omit, insert, variant or equal. Follow next_start.

        ignore_punctuation skips punctuation and spaces. group_variants reports
        characters paired by a variant table separately, using variant_table (a
        TOML file under a read root) or the table of the workspace normalization.
        A result supplies only the passage it shows: compare the same passage
        before calling a difference a variant reading.
        """
        answer = await compared(
            comparison.compare_texts,
            witnesses,
            ignore_punctuation=ignore_punctuation,
            group_variants=group_variants,
            variant_table=variant_table,
        )
        return await respond(answer, partial(page, start=start, limit=page_size))

    @server.tool(annotations=export)
    async def export_comparison(
        witnesses: Witnesses,
        output_prefix: str,
        format: Literal["md", "csv"] = "md",
        ignore_punctuation: bool = False,
        group_variants: bool = False,
        variant_table: str = "",
        force: bool = False,
    ) -> CallToolResult:
        """Write a character comparison to PREFIX.md or PREFIX.csv.

        Takes the same witnesses and options as compare_texts and writes the
        desktop's comparison table with the source, title and link of each result.
        md also holds the compared texts. Writes require a host write root.
        Existing outputs are refused with export_exists; force may replace them
        only on explicit user instruction.
        """
        return await respond(
            await compared(
                comparison.export_comparison,
                witnesses,
                output_prefix,
                format,
                ignore_punctuation=ignore_punctuation,
                group_variants=group_variants,
                variant_table=variant_table,
                force=force,
            )
        )

    @server.tool(annotations=export)
    async def run_cli_export(
        mode: Literal["pair", "words", "dsl"],
        inputs: list[str],
        output_prefix: str,
        first: str = "",
        second: str = "",
        query: str = "",
        pattern_file: str = "",
        expression: str = "",
        a_min: SlotBound = 1,
        a_max: SlotBound = 20,
        b_min: SlotBound = 1,
        b_max: SlotBound = 20,
        scope: Literal["sentence", "clause"] = "sentence",
        run_id: str = "mcp",
        force: bool = False,
    ) -> CallToolResult:
        """Run the existing CLI search/export pipeline on approved input files.

        Inputs are text files or bundles; a folder returns inputs_not_files.

        Writes canonical CSV, JSONL and .run.json using shared Spec 11 formatting,
        CSV formula guards, normalization and source provenance. Host read/write
        roots apply. Existing outputs are refused with export_exists unless
        force=True was explicitly requested by the user. A DSL file and
        expression are mutually exclusive.
        This executes a new local search; use export_search_snapshot for an
        already-retained local/online result instead.
        """
        if pattern_file and expression:
            return present({"error": "bad_request"})
        return await respond(
            await call(
                workspace.run_export,
                mode,
                inputs,
                output_prefix,
                first=first,
                second=second,
                query=query,
                pattern_file=pattern_file,
                expression=expression,
                a_min=a_min,
                a_max=a_max,
                b_min=b_min,
                b_max=b_max,
                scope=scope,
                run_id=run_id,
                force=force,
            )
        )

    @server.tool(annotations=export)
    async def export_search_snapshot(
        search_id: str, output_prefix: str, force: bool = False
    ) -> CallToolResult:
        """Export collected snapshot rows without repeating provider requests.

        Uses snapshot CSV/JSONL schema plus metadata, preserving reference-only
        rows as references (no invented cpe.result grade/positions). This differs
        from canonical CLI export. Writes require a host write root.
        Existing outputs are refused with export_exists; force may replace them
        only on explicit user instruction.
        """
        return await respond(
            await call(
                workspace.export_snapshot,
                service,
                search_id,
                output_prefix,
                force=force,
            )
        )

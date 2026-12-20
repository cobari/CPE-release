use super::*;

fn run(raw: &str, budgets: (usize, usize), barriers: &[usize]) -> Result<Vec<Placement>, Stop> {
    let plan = PlacementPlan::new(
        vec![vec!["甲".into()], vec!["乙".into(), "乙丙".into()]],
        vec![
            (vec![(1, 5, vec!["丁".into()])], true),
            (vec![(0, 0, vec![])], false),
        ],
        Some((1, 5, vec!["丙丁".into()])),
        false,
        None,
    )
    .unwrap();
    let mut search = Search {
        plan: &plan,
        text: &raw.chars().collect::<Vec<_>>(),
        start: 100,
        truncated: true,
        barriers,
        limits: budgets,
        used: 0,
        checkpoint: None,
        found: Vec::new(),
    };
    search.run()?;
    Ok(search.found)
}

#[test]
fn ordered_alternatives_and_truncated_tail() {
    let hits = run("甲𠀀乙丙丁", (20, 20), &[]).unwrap();
    assert_eq!(
        hits[0],
        (0, vec![(100, 0), (102, 0)], 104, 105, false, None)
    );
    assert_eq!(
        hits[1],
        (0, vec![(100, 0), (102, 1)], 105, 105, false, None)
    );
    assert!(run("甲丙乙", (20, 20), &[]).unwrap()[0].4);
    assert!(!run("甲乙", (20, 20), &[]).unwrap()[0].4);
    assert!(run("甲丙乙", (20, 20), &[103]).unwrap().is_empty());
}

#[test]
fn charge_before_exclusions_and_share_the_limit() {
    assert!(matches!(run("甲丁乙", (1, 10), &[]), Err(Stop::States)));
    assert!(matches!(run("甲丙乙", (1, 10), &[101]), Err(Stop::States)));
    assert!(matches!(run("甲丙乙", (2, 10), &[]), Err(Stop::States)));
    assert!(matches!(run("甲丙乙丙", (3, 1), &[]), Err(Stop::Results)));
    assert!(matches!(run("甲丙乙丙", (2, 1), &[]), Err(Stop::States)));
}

#[test]
fn overlap_reuse_keeps_the_full_candidate_count() {
    let hits = run("甲甲甲丙乙丙", (12, 6), &[]).unwrap();
    assert_eq!(hits.len(), 6);
    assert!(matches!(
        run("甲甲甲丙乙丙", (11, 6), &[]),
        Err(Stop::States)
    ));
}

#[test]
fn forbidden_scans_match_full_windows_when_bounds_move_in_either_direction() {
    let text: Vec<_> = "甲甲甲甲乙甲乙甲乙𠀀甲乙丙".chars().collect();
    let ranges: Vec<_> = (0..=text.len())
        .flat_map(|start| (start..=text.len()).map(move |end| (start, end)))
        .collect();
    for value in ["甲", "甲甲甲", "甲甲甲乙", "甲乙甲乙", "𠀀甲", "丙丁"] {
        let literal = Literal::new(value);
        let chars: Vec<_> = value.chars().collect();
        // Each pair of ranges can be successive candidates after alternatives,
        // a shorter barrier-clipped tail or backtracking through a prefix.
        for &(a, b) in &ranges {
            let mut saved = Cursor::default();
            saved.find(&literal, &text, a, b, || Ok(())).unwrap();
            for &(start, end) in &ranges {
                let expected = text[start..end]
                    .windows(chars.len())
                    .position(|s| s == chars)
                    .map(|pos| start + pos + chars.len());
                let hit = saved
                    .clone()
                    .find(&literal, &text, start, end, || Ok(()))
                    .unwrap();
                assert_eq!(hit, expected, "{value} after {a}..{b} then {start}..{end}");
            }
        }
    }
}

#[test]
fn sliding_slots_reuse_a_checked_suffix() {
    use std::cell::Cell;

    let text = vec!['甲'; 65536];
    let checks = Cell::new(0);
    let mut cursor = Cursor::default();
    let literal = Literal::new(&("甲".repeat(512) + "乙"));
    for start in 0..32768 {
        let hit = cursor
            .find(&literal, &text, start, text.len(), || {
                checks.set(checks.get() + 1);
                assert!(checks.get() <= 4, "a checked suffix was scanned again");
                Ok(())
            })
            .unwrap();
        assert!(hit.is_none());
    }
    assert_eq!(checks.get(), 4);
}

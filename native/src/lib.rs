//! Optional accelerators for the shared CPE search engine.

#![forbid(unsafe_code)]

use pyo3::prelude::*;

mod bmp;
mod ends;
mod index;
mod normalize;
mod placement;
mod segment;

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("API_VERSION", 3)?;
    module.add_class::<ends::EndMap>()?;
    module.add_class::<placement::PlacementPlan>()?;
    normalize::register(module)?;
    index::register(module)?;
    segment::register(module)?;
    module.add("SOURCE_SHA256", option_env!("CPE_NATIVE_SOURCE_SHA256"))?;
    Ok(())
}

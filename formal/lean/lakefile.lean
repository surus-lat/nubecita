import Lake
open Lake DSL

package nubecita where
  version := v!"0.1.0"

@[default_target]
lean_lib Nubecita where
  globs := #[.submodules `Nubecita]

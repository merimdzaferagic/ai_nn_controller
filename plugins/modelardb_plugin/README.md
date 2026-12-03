# ModelarDB plugin

`ModelarDBPlugin` is a direct-class AIC storage plugin for Apache Arrow Flight.

Set `MODELARDB_URI` for one endpoint, or `MODELARDB_TARGETS` and
`MODELARDB_DEFAULT_TARGET` for named endpoints. Reads retry by default; writes
only retry when the caller explicitly marks them idempotent.

The plugin is discovered from its package entry point and is requested by apps
as `required_plugins = ["ModelarDB"]`.

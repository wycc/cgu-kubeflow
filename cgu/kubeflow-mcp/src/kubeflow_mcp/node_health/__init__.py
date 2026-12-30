"""Read-only periodic Node / GPU health checks.

The package is independent of the MCP server and the OpenCode skill:
``collect`` reads the Kubernetes API, ``evaluate`` turns the snapshot into
findings and diagnosis, ``report`` renders JSON/Markdown, ``history`` stores
and compares reports, and ``cli`` wires them together for CronJob or manual use.
"""

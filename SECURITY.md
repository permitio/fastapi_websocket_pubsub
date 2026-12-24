# Security policy

## Report a vulnerability

Use [GitHub's private reporting form][report] for vulnerabilities affecting the
`fastapi-websocket-pubsub` package. If the form is unavailable, contact
[support@permit.io](mailto:support@permit.io) to arrange a private report. Keep details
out of public issues and pull requests.

Include the Python, FastAPI, WebSocket RPC and Pub/Sub versions, your broker type if any,
and a minimal example showing the expected and observed behavior. Replace any credentials,
connection strings, private topic names and message bodies with synthetic data.

## Support and disclosure

Security fixes target the latest stable minor series on [PyPI][pypi]. If you use an older
version, please include its version number and whether the issue reproduces on the latest
release.

We respond within 7 calendar days of receiving a report. For confirmed vulnerabilities, we
publish a fix or a security advisory within 90 days of the report.

We coordinate disclosure privately with the reporter. Please keep details private until the
fix or advisory is available.

[report]: https://github.com/permitio/fastapi_websocket_pubsub/security/advisories/new
[pypi]: https://pypi.org/project/fastapi-websocket-pubsub/

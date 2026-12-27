# Security policy

For anyone who has found a vulnerability in the CrossCodex Ingestion Service. Back to the [README](README.md).

## Reporting a vulnerability

Report it privately through GitHub's private vulnerability reporting:
<https://github.com/complytime-labs/crosscodex-ingestion/security/advisories/new>.

Do not open a public issue for a vulnerability. This keeps the details confidential until a fix is available.

When reporting, include:

- A description of the vulnerability and its potential impact
- Steps to reproduce or a proof-of-concept
- Affected versions or components, if known

## Supported versions

Only the latest release of crosscodex-ingestion receives security updates. While the version is 0.0.x, that is the
latest 0.0.x release; older releases are not patched. This service is versioned independently of
[crosscodex](https://github.com/complytime-labs/crosscodex): a crosscodex release does not change which version
of this one is supported, and no particular crosscodex version is needed to use the latest release.

| Version                         | Supported |
|---------------------------------|-----------|
| Latest release (`vX.Y.Z` tag)   | Yes       |
| Older releases                  | No        |

## What to expect

- **Acknowledgment** within 48 hours of your report.
- **Status update** within 7 days with an initial assessment and remediation timeline.
- **Credit** in the release notes, unless you prefer to remain anonymous.

We coordinate disclosure with reporters. We will not pursue legal action against researchers who report in good
faith through this process.

## Trust boundaries

What the service trusts and why is described in:

- [gRPC authentication](docs/usage/configuration.md#grpc-authentication): mutual TLS, and the `tenant_id` the
  service trusts from the caller.
- [Limits and resource sizing](docs/usage/configuration.md#limits-and-resource-sizing): the resource limits on the
  conversion worker that parses untrusted documents.
- [Docling models](README.md#docling-models): the worker runs offline but is not a security sandbox (it can read the attestation key);
  restrict its network at the container level.
- [Structured sources security model](docs/dev/structured-sources.md#security-model): untrusted JSON, CSV and XLSX
  input and its defences.

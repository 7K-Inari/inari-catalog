# external-dns (platform app)

This package is the Inari catalog wrapper for the upstream ExternalDNS Helm
chart. It does not deploy, adopt, migrate, or take ownership of a running
ExternalDNS instance. Runtime ownership remains in
`inari-release-bundle/gitops/operators/external-dns.yaml`; the inari-server
`platform:external-dns` built-in seed remains the compatibility fallback.

## Chart

- repo: https://kubernetes-sigs.github.io/external-dns/
- chart: `external-dns`
- namespace: `external-dns`
- chart version: `1.23.0` (app version `0.23.0`)
- channels: `stable` / `incubating`, both pinned in `chart.yaml`

The generic defaults run one replica (ExternalDNS does not support leader
election), watch Services and Ingresses, use the `txt` registry with the
non-destructive `upsert-only` policy, enable a ServiceMonitor, and set modest
resource requests.

## Environment-owned provider configuration

`values-defaults.yaml` deliberately does not select a DNS provider. Upstream
chart 1.23.0 defaults `provider.name` to `aws`; that is an upstream fallback,
not an Inari environment selection. Every consumer must set `provider.name`
explicitly in environment-owned values rather than relying on that fallback.

Provider credentials, hosted-zone and domain filters, unique TXT ownership,
provider-specific arguments, and Cloudflare settings also belong in the
environment-owned configuration, never in this catalog package. Credentials
must come from externally managed Secrets or workload-identity wiring supplied
by that environment. No literal credentials or provider secret data are stored
here; in particular, the deprecated `secretConfiguration.data` is not a package
default.

## DNSEndpoint prerequisite

The default Service/Ingress configuration does not require `DNSEndpoint`
resources. To use them, configure the upstream `crd` source and its RBAC through
environment-owned values. Before enabling that source or applying
`DNSEndpoint` objects, ensure the `dnsendpoints.externaldns.k8s.io` CRD is
installed and **Established** in the target cluster. This package defines no
separate Inari multi-source API and makes no claim about upstream CRD packaging.

## Values schema

`values.schema.json` is vendored byte-for-byte from upstream chart `1.23.0`.
`tests/run.sh` checks the defaults against it, proves an invalid policy is
rejected, compares it with the exact pulled chart, and validates the rendered
Deployment, RBAC, ServiceMonitor, and absence of embedded environment secrets.

## Render

Render the exact chart without installing it or contacting a cluster:

```sh
helm template external-dns external-dns \
  --repo https://kubernetes-sigs.github.io/external-dns/ \
  --version 1.23.0 \
  --namespace external-dns -f values-defaults.yaml
```

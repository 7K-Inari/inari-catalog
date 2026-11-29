#!/usr/bin/env bash
# Values-schema and exact-chart render tests for the external-dns platform app.
set -euo pipefail
cd "$(dirname "$0")/.."

fail() {
  echo "assertion failed: $*" >&2
  exit 1
}

for required in chart.yaml values-defaults.yaml values.schema.json; do
  [ -f "$required" ] || fail "$required is missing"
done

version=$(python3 - <<'PY'
import yaml

with open("chart.yaml") as f:
    chart = yaml.safe_load(f)

expected = {"stable": "1.23.0", "incubating": "1.23.0"}
assert chart["channels"] == expected, (
    f"chart channels must pin external-dns 1.23.0, got {chart['channels']!r}"
)
print(chart["channels"]["stable"])
PY
)

python3 - <<'PY'
import copy
import json

import yaml
from jsonschema import Draft7Validator
from jsonschema.exceptions import ValidationError

expected_defaults = {
    "replicaCount": 1,
    "policy": "upsert-only",
    "registry": "txt",
    "interval": "1m",
    "sources": ["service", "ingress"],
    "serviceMonitor": {"enabled": True},
    "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}},
}

with open("values-defaults.yaml") as f:
    values = yaml.safe_load(f)
assert values == expected_defaults, (
    "defaults must remain generic and contain only the approved non-secret "
    f"values: {values!r}"
)

with open("values.schema.json") as f:
    schema = json.load(f)
Draft7Validator.check_schema(schema)
validator = Draft7Validator(schema)
validator.validate(values)
print("values-defaults.yaml: schema-valid")

invalid = copy.deepcopy(values)
invalid["policy"] = "delete-everything"
try:
    validator.validate(invalid)
except ValidationError as exc:
    assert list(exc.relative_path) == ["policy"], (
        f"invalid policy produced an unexpected validation path: {exc.relative_path}"
    )
else:
    raise AssertionError("invalid policy was accepted by values.schema.json")
print("invalid policy: rejected")
PY

chart_dir=""
tmpdir=$(mktemp -d)
trap 'rm -rf -- "$tmpdir"' EXIT

helm pull external-dns \
  --repo https://kubernetes-sigs.github.io/external-dns/ \
  --version "$version" --untar --untardir "$tmpdir"
chart_dir="$tmpdir/external-dns"

if ! cmp -s values.schema.json "$chart_dir/values.schema.json"; then
  echo "values.schema.json differs from upstream chart $version" >&2
  diff -u "$chart_dir/values.schema.json" values.schema.json || true
  exit 1
fi
echo "values.schema.json: byte-identical to chart $version"

helm template external-dns "$chart_dir" \
  --namespace external-dns -f values-defaults.yaml > "$tmpdir/render.yaml"

python3 - "$tmpdir/render.yaml" <<'PY'
import sys

import yaml

with open(sys.argv[1]) as f:
    documents = [doc for doc in yaml.safe_load_all(f) if doc]


def of_kind(kind):
    return [doc for doc in documents if doc.get("kind") == kind]


def one(kind, name):
    matches = [
        doc for doc in of_kind(kind)
        if doc.get("metadata", {}).get("name") == name
    ]
    assert len(matches) == 1, (
        f"expected one {kind}/{name}, got {len(matches)}"
    )
    return matches[0]


assert not of_kind("Secret"), "default render must not contain Secret objects"

deployment = one("Deployment", "external-dns")
assert deployment["metadata"]["namespace"] == "external-dns"
deployment_spec = deployment["spec"]
assert deployment_spec["replicas"] == 1
pod_spec = deployment_spec["template"]["spec"]
assert pod_spec["serviceAccountName"] == "external-dns"
containers = [c for c in pod_spec["containers"] if c["name"] == "external-dns"]
assert len(containers) == 1
container = containers[0]
assert container["image"] == "registry.k8s.io/external-dns/external-dns:v0.23.0"
assert container.get("resources", {}).get("requests") == {
    "cpu": "50m", "memory": "128Mi"
}
assert not container.get("env"), "default render must not inject environment values"

args = container["args"]
required_args = {
    "--interval=1m",
    "--source=service",
    "--source=ingress",
    "--policy=upsert-only",
    "--registry=txt",
}
assert required_args.issubset(args), (
    f"Deployment arguments are missing {sorted(required_args.difference(args))}"
)
for forbidden in ("--dry-run", "--registry=noop", "--provider=noop"):
    assert forbidden not in args, f"development no-op argument rendered: {forbidden}"
for prefix in (
    "--domain-filter=",
    "--exclude-domains=",
    "--zone-id-filter=",
    "--cloudflare-",
    "--txt-owner-id=",
    "--txt-prefix=",
    "--txt-suffix=",
):
    assert not any(arg.startswith(prefix) for arg in args), (
        f"environment-specific argument prefix rendered: {prefix}"
    )
for volume in pod_spec.get("volumes", []):
    assert "secret" not in volume, (
        f"provider secret volume rendered by defaults: {volume!r}"
    )

service_account = one("ServiceAccount", "external-dns")
assert service_account["metadata"]["namespace"] == "external-dns"

cluster_role = one("ClusterRole", "external-dns")
actual_rules = {
    (
        frozenset(rule.get("apiGroups", [])),
        frozenset(rule.get("resources", [])),
        frozenset(rule.get("verbs", [])),
    )
    for rule in cluster_role["rules"]
}
expected_rules = {
    (frozenset({""}), frozenset({"nodes"}), frozenset({"list", "watch"})),
    (frozenset({""}), frozenset({"pods"}), frozenset({"get", "watch", "list"})),
    (frozenset({""}), frozenset({"services"}), frozenset({"get", "watch", "list"})),
    (
        frozenset({"discovery.k8s.io"}),
        frozenset({"endpointslices"}),
        frozenset({"get", "watch", "list"}),
    ),
    (
        frozenset({"extensions", "networking.k8s.io"}),
        frozenset({"ingresses"}),
        frozenset({"get", "watch", "list"}),
    ),
}
assert actual_rules == expected_rules, (
    f"unexpected external-dns RBAC rules: {actual_rules!r}"
)

binding = one("ClusterRoleBinding", "external-dns-viewer")
assert binding["roleRef"] == {
    "apiGroup": "rbac.authorization.k8s.io",
    "kind": "ClusterRole",
    "name": "external-dns",
}
assert binding["subjects"] == [{
    "kind": "ServiceAccount",
    "name": "external-dns",
    "namespace": "external-dns",
}]

service_monitor = one("ServiceMonitor", "external-dns")
assert service_monitor["metadata"]["namespace"] == "external-dns"
assert service_monitor["spec"]["endpoints"][0]["port"] == "http"
assert service_monitor["spec"]["endpoints"][0]["path"] == "/metrics"
print("exact-chart Deployment/RBAC/ServiceMonitor and secret-free render: valid")
PY

echo "external-dns (platform-app): OK"

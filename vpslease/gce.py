"""Zonal Compute v1 adapter. The transport is injected by the isolated stand."""

import http.client
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from jsonschema import Draft202012Validator

from .provider import labels, owned, ProviderError, stack

DISCOVERY = json.loads(Path(__file__).with_name("compute-v1.json").read_text())
INSTANCE = Draft202012Validator(DISCOVERY["schema"])


def insert_body(spec):
    zone = spec["zone"]
    family, tier = spec["network"]["family"], spec["network"]["tier"].upper()
    nic = dict(
        stackType=stack(family),
        subnetwork=f"projects/{spec['project']}/regions/{spec['region']}/subnetworks/{spec['subnet']}",
    )
    if family != "ipv6":
        nic["accessConfigs"] = [dict(name="External NAT", type="ONE_TO_ONE_NAT", networkTier=tier)]
    if family != "ipv4":
        nic["ipv6AccessConfigs"] = [dict(name="external-ipv6", type="DIRECT_IPV6", networkTier=tier)]
    scheduling = dict(provisioningModel=spec["market"].upper())
    if spec["market"] == "spot":
        scheduling.update(
            instanceTerminationAction="DELETE", automaticRestart=False, onHostMaintenance="TERMINATE"
        )
    metadata = {"enable-oslogin": "TRUE", "block-project-ssh-keys": "TRUE", **spec.get("metadata", {})}
    accounts = [dict(email=spec["service_account"], scopes=[])] if spec.get("service_account") else []
    params = dict(
        diskName=spec["name"],
        sourceImage=spec["image"],
        diskSizeGb="10",
        diskType=f"zones/{zone}/diskTypes/pd-standard",
        labels=labels(spec),
    )
    # Disk gets its own ownership check and journaled deletion.
    body = dict(
        name=spec["name"],
        machineType=f"zones/{zone}/machineTypes/{spec['machine']}",
        labels=labels(spec),
        disks=[dict(boot=True, autoDelete=False, initializeParams=params)],
        networkInterfaces=[nic],
        scheduling=scheduling,
        serviceAccounts=accounts,
        metadata=dict(items=[dict(key=k, value=v) for k, v in metadata.items()]),
    )
    INSTANCE.validate(body)
    return body


class ComputeTransport:
    """Operator supplies a refreshed short-lived OAuth token outside the state directory."""

    def __init__(self, token_file):
        self.token_file = Path(token_file)

    def __call__(self, method, path, query, body, api="compute"):
        host, base = {
            "compute": ("compute.googleapis.com", "/compute/v1/"),
            "resource-manager": ("cloudresourcemanager.googleapis.com", "/v3/"),
            "monitoring": ("monitoring.googleapis.com", "/v3/"),
        }[api]
        conn = http.client.HTTPSConnection(host, timeout=5)
        try:
            token = self.token_file.read_text().strip()
            url = base + path + ("?" + urlencode(query) if query else "")
            conn.request(
                method,
                url,
                json.dumps(body) if body else None,
                {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            )
            res = conn.getresponse()
            payload = res.read()
            return res.status, json.loads(payload) if payload else {}
        except (OSError, ValueError, http.client.HTTPException):
            raise ProviderError("transport-error", "Compute API response could not be confirmed") from None
        finally:
            conn.close()


class GoogleCompute:
    def __init__(self, transport):
        self.transport = transport

    def call(self, method, spec, *, params=None, query=None, body=None, allow_missing=False):
        route = DISCOVERY["methods"][method]
        params = {"project": spec["project"], "zone": spec["zone"], **(params or {})}
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9-]*", v) for v in params.values()):
            raise ProviderError("invalid-scope", "Invalid provider resource path", False)
        path = route["path"].format(**params)
        if set(query or {}) - set(route["parameters"]):
            raise ValueError("Unknown Compute API query field")
        status, response = self.transport(route["httpMethod"], path, query or {}, body)
        if status == 404 and allow_missing:
            return None
        if not 200 <= status < 300:
            raise ProviderError(
                f"google-{status}", f"Compute {method} returned HTTP {status}", status not in (400, 422)
            )
        return response

    def get(self, spec, kind):
        return self.call(kind + ".get", spec, params={kind[:-1]: spec["name"]}, allow_missing=True)

    @staticmethod
    def _target(spec, action):
        kind = "disks" if action == "delete-disk" else "instances"
        return f"projects/{spec['project']}/zones/{spec['zone']}/{kind}/{spec['name']}"

    def _check_op(self, spec, action, op, rid):
        target = urlsplit(op.get("targetLink", "")).path.removeprefix("/compute/v1/")
        expected_type = "insert" if action == "insert" else "delete"
        if (
            op.get("clientOperationId") != rid
            or target != self._target(spec, action)
            or op.get("operationType") != expected_type
            or not op.get("name")
        ):
            raise ProviderError("operation-mismatch", "Cannot verify zonal operation against saved intent")
        return op["name"]

    def find_operation(self, spec, action, rid):
        query = {"filter": f'clientOperationId = "{uuid.UUID(rid)}"'}
        while True:
            page = self.call("zoneOperations.list", spec, query=query)
            for op in page.get("items", []):
                if op.get("clientOperationId") == rid:
                    return self._check_op(spec, action, op, rid)
            if not page.get("nextPageToken"):
                return None
            query["pageToken"] = page["nextPageToken"]

    def _verify_project(self, spec):
        number = spec["project_number"]
        if not re.fullmatch(r"[0-9]+", number):
            raise ProviderError("invalid-project", "Expected a numeric Google project number", False)
        name = "projects/" + number
        status, project = self.transport("GET", name, {}, None, "resource-manager")
        if status != 200:
            raise ProviderError("project-unverified", f"Resource Manager projects.get returned HTTP {status}")
        if (
            project.get("name") != name
            or project.get("projectId") != spec["project"]
            or project.get("state") != "ACTIVE"
        ):
            raise ProviderError(
                "project-mismatch", "Project number does not identify the approved active project", False
            )

    def _subnetwork(self, spec):
        subnet = self.call(
            "subnetworks.get", spec, params={"region": spec["region"], "subnetwork": spec["subnet"]}
        )
        if subnet.get("region", "").split("/")[-1] != spec["region"] or subnet.get("name") != spec["subnet"]:
            raise ProviderError("wrong-subnet", "Subnetwork differs from approved placement", False)
        family = spec["network"]["family"]
        supports = {
            "ipv4": {"IPV4_ONLY", "IPV4_IPV6"},
            "ipv6": {"IPV6_ONLY", "IPV4_IPV6"},
            "dual": {"IPV4_IPV6"},
        }
        if subnet.get("stackType", "IPV4_ONLY") not in supports[family]:
            raise ProviderError("subnet-family", "Subnet does not support selected address family", False)
        if family != "ipv4" and subnet.get("ipv6AccessType") != "EXTERNAL":
            raise ProviderError("subnet-ipv6", "Subnet does not support external IPv6", False)

    def verify_placement(self, spec):
        self._verify_project(spec)
        self._subnetwork(spec)

    def submit(self, spec, action, rid):
        if action == "insert":
            self.verify_placement(spec)
            response = self.call("instances.insert", spec, query={"requestId": rid}, body=insert_body(spec))
        else:
            kind = "instances" if action == "delete-vm" else "disks"
            response = self.call(
                kind + ".delete", spec, params={kind[:-1]: spec["name"]}, query={"requestId": rid}
            )
        return self._check_op(spec, action, response, rid)

    def poll(self, spec, name, rid, action):
        op = self.call("zoneOperations.get", spec, params={"operation": name}, allow_missing=True)
        if op is None:
            kind = "disks" if action == "delete-disk" else "instances"
            obj = self.get(spec, kind)
            if action == "insert" and obj:
                return dict(done=True, error=None, target_id=owned(spec, obj, None))
            if action != "insert" and obj is None:
                return dict(done=True, error=None, target_id=None)
            raise ProviderError("operation-expired", "Cannot prove result of expired zonal operation")
        self._check_op(spec, action, op, rid)
        return dict(
            done=op.get("status") == "DONE",
            error="compute-error" if op.get("error") else None,
            target_id=op.get("targetId"),
        )

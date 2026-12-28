"""The access decision. A pure function: no I/O, no clock, easy to test.

Allowed only when ALL hold: the node is not this server, the node has no tags, the user is
the owner, and the node is in the device list. One exception: a peer agent server's node may
call GET /health only (the peer-down check), whatever its user or tags, because servers are
tagged `tag:agent-server` once the ACLs are in place (plan section 8).

Refusal reasons go to the audit log only; the client always gets {"error": "forbidden"}.
"""
import dataclasses

HEALTH_PATH = "/health"

ROLE_DEVICE = "device"
ROLE_PEER = "peer"


@dataclasses.dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str | None = None   # None when allowed
    role: str | None = None     # "device" or "peer" when allowed
    device_name: str | None = None


def refuse(reason):
    return Decision(False, reason)


def decide(identity, config, devices, method, path, devices_error=None):
    """Decide one request.

    identity: whois.Identity, or None when whois failed.
    config: config.Config (owner_login, self_node, peer_nodes).
    devices: mapping node StableID -> device name (from DeviceList.current()).
    devices_error: set when the device list could not be loaded (fail closed).
    """
    if identity is None:
        return refuse("whois failed")
    node = identity.node
    if not node:
        return refuse("whois failed")
    if node == config.self_node:
        # A local process or an SSH tunnel looks like the server's own node. Never allowed,
        # even if the node somehow got into the device list.
        return refuse("self node")
    if node in config.peer_nodes:
        if method == "GET" and path == HEALTH_PATH:
            return Decision(True, role=ROLE_PEER)
        return refuse("peer node: health only")
    if identity.tags:
        return refuse("tagged node")
    if identity.user != config.owner_login:
        return refuse("wrong user")
    if devices_error:
        return refuse("device list error")
    name = devices.get(node)
    if name is None:
        return refuse("node not listed")
    return Decision(True, role=ROLE_DEVICE, device_name=name)

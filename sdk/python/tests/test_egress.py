from sandstorm import Sandbox
from test_sandbox import master, controller  # noqa: F401


def test_creation_preserves_explicit_closed_policy_and_empty_lists(master, controller):
    policy = {"internet": False, "allow": [], "deny": []}
    Sandbox("py", controller=controller, egress=policy)
    assert master.seen("POST", "/v1/sandboxes")[0][2]["egress"] == policy
    controller.spawn_sandboxes("tag", n=2, egress=policy)
    assert master.seen("POST", "/v1/sandboxes")[-1][2]["egress"] == policy


def test_sandbox_policy_changes_update_info_without_losing_credentials(master, controller):
    sandbox = Sandbox("py", controller=controller)
    original = master.answer
    master.answer = lambda method, path, body, headers: (200, {"internet": False, "deny": ["203.0.113.0/24"]}) if path.endswith("/egress") else original(method, path, body, headers)
    result = sandbox.set_egress({"allow": []})
    assert result == sandbox.info["egress"]
    assert master.seen("POST", "/egress")[0][2] == {"allow": []}
    assert sandbox.commands.run("true").exit_code == 0


def test_default_policy_helpers_preserve_patch_semantics(master, controller):
    master.answer = lambda method, path, body, headers: (200, {"internet": True})
    assert controller.get_default_egress() == {"internet": True}
    controller.set_default_egress({"internet": False})
    assert master.seen("POST", "/v1/egress")[0][2] == {"internet": False}

#!/usr/bin/env python3
"""Unit tests for the provider-catalog resolution (zero model spend).

The headless ZCode CLI loads ZCode's built-in provider catalog from the file
countersign hands it. That pin used to be the catalog shipped with the app,
which predates GLM-5.4; the catalog carrying it is the runtime-refreshed
copy under ~/.zcode/v2/runtime/provider/. scripts/zcode_common.py now pins
the highest-revision catalog available and reads its rules the way the CLI
does. These tests exercise that machinery against a fake app layout and a
temporary HOME: revision choice across the real three-level runtime layout,
ties and fallbacks, unreadable copies, endpoint scoping, the env pin, and
the rule resolution (including the revision-48 shape that a longest-pattern
heuristic mis-reads). Run: python3 tests/test_zcode_catalog.py
"""
import contextlib
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

import zcode_common as zc  # noqa: E402

failures = []


def check(name: str, cond, detail: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


@contextlib.contextmanager
def clean_home(home: Path, **env):
    """Run with a temporary HOME and none of the host's ZCode overrides."""
    saved = {k: os.environ.get(k) for k in
             ("HOME", "ZCODE_DATA_BASE_DIR", "ZCODE_BASE_URL",
              "ZCODE_ENDPOINT_ORIGIN", "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE")}
    os.environ["HOME"] = str(home)
    for k in saved:
        if k != "HOME":
            os.environ.pop(k, None)
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def levels(values):
    return {"optionSpecs": {"reasoningLevel": {"values": values}}} if values else {"properties": {}}


def rule(match, values):
    return {"modelMatch": match, "config": levels(values)}


# The GLM model rules of the two real catalogs (patterns and order as
# shipped with app 3.18.2 / as refreshed to revision 48, 2026-11-26), with
# the non-GLM rules left out.
SHIPPED_RULES = [
    rule(".*", ["disabled", "enabled"]),
    rule(".*glm-5.*", ["disabled", "enabled"]),
    rule(".*GLM-5\\.2.*", ["disabled", "high", "max"]),
    rule(".*GLM-5-Turbo.*", ["disabled", "enabled"]),
    rule(".*glm-5\\.3.*", ["low", "high", "max"]),
    rule(".*glm-5\\.3-flash.*", None),
    rule(".*glm-5\\.1.*", ["disabled", "enabled"]),
    rule(".*gpt-5\\.6.*", ["none", "low", "medium", "high", "xhigh", "max"]),
]
REFRESHED_RULES = [
    rule(".*", ["disabled", "enabled"]),
    rule("(?:.*/)?glm[^/]*", ["low", "high", "max"]),
    rule("(?:.*/)?glm-5(?:-[0-9]{6,8})?", ["disabled", "enabled"]),
    rule(".*GLM-5\\.2.*", ["disabled", "high", "max"]),
    rule(".*GLM-5-Turbo.*", ["disabled", "enabled"]),
    rule(".*glm-5\\.3.*", ["low", "high", "max"]),
    rule(".*glm-5\\.3-flash.*", None),
    rule(".*glm-5\\.1.*", ["disabled", "enabled"]),
    rule(".*gpt-5\\.6.*", ["none", "low", "medium", "high", "xhigh", "max"]),
]


def catalog(revision, plan_models, rules, exact=()):
    """A built-in catalog in the real shape."""
    return {
        "schemaVersion": 1, "revision": revision,
        "config": {
            "providerConfigRules": {
                "providerRules": [{"providerId": "account:zai-individual-coding-plan",
                                   "config": {"builtinModelIds": list(plan_models)}}],
                "templateRules": [{"templateId": "zai-api",
                                   "config": {"builtinModelIds": list(plan_models)}}],
            },
            "modelConfigRules": {
                "modelRules": list(rules),
                "modelApiRules": [], "providerSiteRules": [],
                "templateModelRules": [
                    {"templateId": "zai-api", "modelId": m, "config": {"enabled": True}}
                    for m in plan_models],
                "builtinProviderModelRules": [
                    {"providerId": p, "modelId": m, "config": {"enabled": True}}
                    for p, m in exact],
            },
        },
    }


SHIPPED = dict(revision=44, plan_models=("GLM-5.3", "GLM-5.3-Flash"), rules=SHIPPED_RULES,
               exact=(("account:zai-individual-coding-plan", "GLM-5.3"),))
REFRESHED = dict(revision=48, plan_models=("GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"),
                 rules=REFRESHED_RULES,
                 exact=(("account:zai-individual-coding-plan", "GLM-5.4"),
                        ("account:zai-individual-coding-plan", "GLM-5.3")))
ENDPOINT = "endpoint-" + hashlib.sha256(b"https://zcode.z.ai").hexdigest()[:32]


def fake_app(root: Path, **spec) -> Path:
    """A fake ZCode app whose shipped catalog is `spec`; returns the bundle."""
    res = root / "resources"
    (res / "config" / "provider").mkdir(parents=True)
    (res / "config" / "provider" / "zcode-builtin.json").write_text(
        json.dumps(catalog(**spec)), encoding="utf-8")
    (res / "glm").mkdir()
    bundle = res / "glm" / "zcode.cjs"
    bundle.write_text("// fake cli bundle\n", encoding="utf-8")
    return bundle


def refreshed_copy(home: Path, app_version: str, endpoint: str = ENDPOINT):
    """The runtime-refreshed catalog slot for one app version + endpoint."""
    d = home / ".zcode" / "v2" / "runtime" / "provider" / "linux-x86_64" / app_version / endpoint
    d.mkdir(parents=True)
    return d / "zcode-builtin.json"


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")


def cfg_for(bundle):
    return SimpleNamespace(zcode_cmd=["node", str(bundle)])


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="zc-catalog-test-") as td:
        tmp = Path(td)
        home = tmp / "home"
        home.mkdir()

        # ---- the resolver ---------------------------------------------------
        print("scenario 1: highest revision wins across the runtime layout")
        with clean_home(home):
            bundle = fake_app(tmp / "app1", **SHIPPED)
            cfg = cfg_for(bundle)
            shipped = bundle.parent.parent / "config" / "provider" / "zcode-builtin.json"
            check("shipped catalog alone is the pin", zc.resolve_zcode_builtin_catalog(cfg) == shipped)
            # the CLI's layout: runtime/provider/<platform>/<appVersion>/<endpoint>/
            older = refreshed_copy(home, "3.17.2")
            write_json(older, catalog(revision=43, plan_models=SHIPPED["plan_models"], rules=SHIPPED_RULES))
            check("a runtime copy OLDER than the shipped one loses",
                  zc.resolve_zcode_builtin_catalog(cfg) == shipped)
            newer = refreshed_copy(home, "3.18.2")
            write_json(newer, catalog(**REFRESHED))
            check("the newer runtime copy is the pin",
                  zc.resolve_zcode_builtin_catalog(cfg) == newer)
            # revision decides, not the dir's name or age: a stale dir from a
            # newer-looking app version must not win on its own
            stale = refreshed_copy(home, "4.0.0")
            write_json(stale, catalog(revision=45, plan_models=SHIPPED["plan_models"], rules=SHIPPED_RULES))
            check("revision, not the app-version dir, decides",
                  zc.resolve_zcode_builtin_catalog(cfg) == newer, str(zc.resolve_zcode_builtin_catalog(cfg)))

            print("scenario 2: ties, fallbacks and non-bundle commands")
            tie = refreshed_copy(home, "3.16.3")
            write_json(tie, catalog(**SHIPPED))
            for p in (older, newer, stale):
                p.unlink()
            check("a tie keeps the shipped file (the CLI's own choice)",
                  zc.resolve_zcode_builtin_catalog(cfg) == shipped)
            tie.unlink()
            check("no runtime copies -> shipped", zc.resolve_zcode_builtin_catalog(cfg) == shipped)
            stub = SimpleNamespace(zcode_cmd=[sys.executable, str(tmp / "stub_zcode.py")])
            check("non-bundle command with no runtime copies -> None",
                  zc.resolve_zcode_builtin_catalog(stub) is None)
            only = refreshed_copy(home, "0.0.0-dev")
            write_json(only, catalog(**REFRESHED))
            check("non-bundle command still finds a runtime copy",
                  zc.resolve_zcode_builtin_catalog(stub) == only)
            check("no .cjs argument at all -> runtime copies only, never the shipped file",
                  zc.resolve_zcode_builtin_catalog(SimpleNamespace(zcode_cmd=[])) == only)

            print("scenario 3: unreadable copies are skipped, never selected")
            partial = refreshed_copy(home, "3.15.3")
            write_json(partial, '{"schemaVersion":1,"revision":99,"config":{"pro')   # mid-write
            check("truncated copy is not the pin", zc.resolve_zcode_builtin_catalog(cfg) == only)
            write_json(partial, '{"schemaVersion":1,"revision":"99","config":{}}')
            check("non-integer revision is not trusted", zc.resolve_zcode_builtin_catalog(cfg) == only)
            write_json(partial, '{"schemaVersion":1,"revision":true,"config":{}}')
            check("boolean revision is not trusted", zc.resolve_zcode_builtin_catalog(cfg) == only)
            write_json(partial, '{"schemaVersion":1,"config":{}}')
            check("missing revision is not trusted", zc.resolve_zcode_builtin_catalog(cfg) == only)
            partial.unlink()
            only.unlink()
            write_json(shipped, "not json at all")
            check("everything unreadable -> None (caller leaves the CLI unpinned)",
                  zc.resolve_zcode_builtin_catalog(cfg) is None)
            write_json(shipped, catalog(**SHIPPED))
            write_json(only, catalog(**REFRESHED))
            check("zcode_catalog_revision reads an int and nothing else",
                  zc.zcode_catalog_revision(shipped) == 44
                  and zc.zcode_catalog_revision(partial) is None
                  and zc.zcode_catalog_revision(None) is None)

            print("scenario 4: endpoint scoping and the data-base override")
            other_endpoint = "endpoint-" + hashlib.sha256(b"https://zcode.example.test").hexdigest()[:32]
            foreign = refreshed_copy(home, "3.18.2", other_endpoint)
            write_json(foreign, catalog(revision=60, plan_models=SHIPPED["plan_models"], rules=SHIPPED_RULES))
            check("no override: every endpoint dir qualifies",
                  zc.resolve_zcode_builtin_catalog(cfg) == foreign)
            os.environ["ZCODE_BASE_URL"] = "https://zcode.z.ai"
            check("ZCODE_BASE_URL narrows to that endpoint's dir",
                  zc.resolve_zcode_builtin_catalog(cfg) == only, str(zc.resolve_zcode_builtin_catalog(cfg)))
            os.environ["ZCODE_BASE_URL"] = "https://zcode.z.ai/some/prefix"   # origin decides
            check("the endpoint key is the URL origin, as the CLI names it",
                  zc._zcode_runtime_endpoint_dirname() == ENDPOINT, zc._zcode_runtime_endpoint_dirname())
            os.environ.pop("ZCODE_BASE_URL")
            os.environ["ZCODE_ENDPOINT_ORIGIN"] = "https://zcode.example.test"
            check("ZCODE_ENDPOINT_ORIGIN narrows the same way",
                  zc.resolve_zcode_builtin_catalog(cfg) == foreign)
            os.environ.pop("ZCODE_ENDPOINT_ORIGIN")
            os.environ["ZCODE_BASE_URL"] = "not a url"
            check("an unusable override does not narrow (nor crash)",
                  zc.resolve_zcode_builtin_catalog(cfg) == foreign)
            os.environ.pop("ZCODE_BASE_URL")
            foreign.unlink()
            relocated = tmp / "data-base"
            os.environ["ZCODE_DATA_BASE_DIR"] = str(relocated)
            check("ZCODE_DATA_BASE_DIR moves the runtime root (no copies there -> shipped)",
                  zc.resolve_zcode_builtin_catalog(cfg) == shipped)
            moved = refreshed_copy(relocated, "3.18.2")
            write_json(moved, catalog(**REFRESHED))
            check("ZCODE_DATA_BASE_DIR: the relocated copy is found",
                  zc.resolve_zcode_builtin_catalog(cfg) == moved)
            moved.unlink()
            os.environ.pop("ZCODE_DATA_BASE_DIR")

            print("scenario 5: the env pin")
            v2 = home / ".zcode" / "v2"
            env = zc._zcode_provider_env(cfg)
            check("pins the highest-revision catalog with the real path",
                  env.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE") == str(only), str(env))
            check("no personal catalog yet -> builtin-only",
                  "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE" not in env)
            (v2 / "provider_config.json").write_text("{}", encoding="utf-8")
            env = zc._zcode_provider_env(cfg)
            check("personal catalog paired once `zcode login` wrote it",
                  env.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE") == str(v2 / "provider_config.json"), str(env))
            os.environ["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = str(shipped)
            check("a pre-set pin wins (the desktop app exports one)",
                  zc._zcode_provider_env(cfg) == {})
            os.environ.pop("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE")
            check("`zcode` on PATH: nothing to pin", zc._zcode_provider_env(stub) == {})

            # ---- reading the catalog -------------------------------------------
            print("scenario 6: rule resolution follows the CLI, not pattern length")

            def levels_are(cat, model, expected):
                """(ok, detail) for check(): the catalog's levels for a model."""
                got = zc.zcode_model_levels(cat, model)
                return got == expected, str(got)

            check("shipped catalog (rev 44): GLM-5.3 low/high/max",
                  *levels_are(shipped, "GLM-5.3", ["low", "high", "max"]))
            check("shipped catalog: GLM-5.3-Flash inherits the glm-5.3 rule (its own has no values)",
                  *levels_are(shipped, "GLM-5.3-Flash", ["low", "high", "max"]))
            check("shipped catalog: no GLM-5.4 -> the generic glm-5 levels",
                  *levels_are(shipped, "GLM-5.4", ["disabled", "enabled"]))
            check("refreshed catalog (rev 48): GLM-5.4 is low/high/max (the glm rule before glm-5)",
                  *levels_are(only, "GLM-5.4", ["low", "high", "max"]))
            check("refreshed catalog: GLM-5.3 keeps low/high/max (a longest-pattern pick said disabled/enabled)",
                  *levels_are(only, "GLM-5.3", ["low", "high", "max"]))
            check("refreshed catalog: GLM-5.3-Flash low/high/max",
                  *levels_are(only, "GLM-5.3-Flash", ["low", "high", "max"]))
            check("refreshed catalog: GLM-5.1 stays an on/off model",
                  *levels_are(only, "GLM-5.1", ["disabled", "enabled"]))
            check("refreshed catalog: a date-stamped glm-5 id is on/off (the suffix rule anchors)",
                  *levels_are(only, "GLM-5-20261126", ["disabled", "enabled"]))
            check("unrelated families untouched",
                  *levels_are(only, "gpt-5.6", ["none", "low", "medium", "high", "xhigh", "max"]))
            check("matching is case-insensitive, as the CLI's is",
                  *levels_are(only, "glm-5.4", ["low", "high", "max"]))
            check("unreadable catalog -> None", zc.zcode_model_levels(partial, "GLM-5.4") is None)

            print("scenario 7: rule resolution edges")
            edges = tmp / "edges.json"
            write_json(edges, {"config": {"modelConfigRules": {"modelRules": [
                rule(".*", ["a"]),
                rule("gl[m].*", ["b", "c"]),
                rule("glm-5\\.4", None),                      # later match, no values
                rule("(?<name>glm)-5\\.4", ["js"]),          # JS-only pattern; would match
                {"config": levels(["z"])},                   # a rule with no pattern at all
            ], "templateModelRules": [], "builtinProviderModelRules": [
                {"providerId": "p", "modelId": "GLM-5.4", "config": {"enabled": True}},
                {"providerId": "p", "modelId": "GLM-5.5", "config": levels(["y"])},
            ]}}})
            check("a later matching rule without values keeps the earlier levels (and a JS-only pattern is skipped)",
                  *levels_are(edges, "GLM-5.4", ["b", "c"]))
            check("an exact rule is overlaid last and wins for its own model",
                  *levels_are(edges, "GLM-5.5", ["y"]))
            check("exact rules leave other models alone",
                  *levels_are(edges, "GLM-5.6", ["b", "c"]))
            no_match = tmp / "no-match.json"
            write_json(no_match, {"config": {"modelConfigRules": {"modelRules": [rule("glm.*", ["a"])]}}})
            check("no rule with values matches -> None", zc.zcode_model_levels(no_match, "zzz") is None)

            print("scenario 8: the models a catalog lists")
            listed = zc.zcode_catalog_models(only)
            check("plan models + exact rules",
                  {"GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"} <= listed, str(sorted(listed)))
            check("shipped catalog does not list GLM-5.4",
                  "GLM-5.4" not in zc.zcode_catalog_models(shipped))
            check("unreadable -> empty set", zc.zcode_catalog_models(partial) == set())

            print("scenario 9: the default model and the heal seed")
            cli_config = home / ".zcode" / "cli" / "config.json"
            check("the GLM default is GLM-5.4", zc.ZCODE_DEFAULT_MODEL == "GLM-5.4")
            check("the heal seed pins it",
                  zc.ZCODE_CLI_CONFIG_DEFAULTS["model"]["main"] == "zai-coding-plan/GLM-5.4")
            added = zc.heal_zcode_cli_config()
            check("heal seeds the GLM-5.4 pin on a fresh device",
                  added is not None and "model.main" in added
                  and json.loads(cli_config.read_text(encoding="utf-8"))["model"]["main"]
                  == "zai-coding-plan/GLM-5.4", str(added))
            check("a second heal has nothing to add", zc.heal_zcode_cli_config() == [])
            cli_config.write_text(
                json.dumps({"model": {"main": "zai-coding-plan/GLM-5.3"}}), encoding="utf-8")
            added = zc.heal_zcode_cli_config()
            check("heal never overwrites an existing pin (a deliberate GLM-5.3 stays)",
                  "model.main" not in (added or ["model.main"])
                  and json.loads(cli_config.read_text(encoding="utf-8"))["model"]["main"]
                  == "zai-coding-plan/GLM-5.3", str(added))

    print(failures and f"\n{len(failures)} FAILURE(S): {failures}" or "\nALL SCENARIOS PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()

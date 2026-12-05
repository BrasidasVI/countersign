**Headless CLI auth broken since the 2026-10-19 update — `api.z.ai/api/auth/z/login` rejects ALL tokens**

ZCode desktop 3.15.3 (Linux x64), bundled CLI 0.16.9, GLM individual coding plan. Worked until the Oct 19 auto-update; every headless run since fails at auth:

```
$ node /opt/ZCode/resources/glm/zcode.cjs --prompt "hi" --json --mode plan --no-color
[project-access-token] { family: 'zai', stage: 'resolve', code: 'project_token_login_failed' }
Error: Turn execution failed
```

Cause isolated to the project-token exchange. It returns the same error for everything:

```
$ curl -s -X POST https://api.z.ai/api/auth/z/login -H 'Content-Type: application/json' -d '{"token":"anything"}'
{"code": 500, "msg": "Z.ai user information is invalid"}
```

Identical response for an empty string, a garbage string, and my valid OAuth token — the endpoint isn't validating tokens at all, so this is not account-specific:

- Desktop app works fine on the same account at the same time
- A fresh `zcode login` succeeds; the seconds-old token is still rejected
- Fails identically in a clean environment (`env -i`, no `ZCODE_*` vars) and with `--surface desktop`

Trace IDs: `66d8bc1b-bdbb-48cb-90f1-781b67137ab1`, `8501b8a5-b3c4-490f-8ccf-041b652bf9b7`, `94bd8201-aa6e-48b0-adaa-76dfb31060d4`

Question: is `/api/auth/z/login` intentionally disabled (auth migration) or is this a regression? If it moved, what is the supported headless auth path now?

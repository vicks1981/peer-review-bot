# Contributing

Contributions that preserve this project's core principles are welcome:

1. **Zero third-party runtime dependencies:** Both `peer_review_bot/` and `relay/` rely exclusively on the Python standard library.
2. **Environment neutrality:** Never introduce employer names, tenant URLs, internal project keys, workflow names, email addresses, or user IDs in code, tests, docs, or commit messages. Use `tracker.example.com`, `you@example.com`, and `U0000000000`.
3. **Test coverage:** Every behavior change or bug fix should include offline `unittest` coverage (and localhost fake-server tests when touching HTTP paths).

## Local Development

```sh
python3 -m unittest discover -s tests -v
python3 -m peer_review_bot --demo
```

Please run the full test suite and confirm no local secrets or runtime artifacts are staged before opening a pull request.

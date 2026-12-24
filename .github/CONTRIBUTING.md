# Contributing

Bug reports, ideas and small fixes are welcome.

## Before you share anything

Never put your own `release.json`, `apps.json`, reports, bundles, server names or `.env` values in an issue or a pull request. Use made-up names such as `myapp`, as in `examples/release.example.json`.

## Suggest a change

1. For anything larger than a small fix, open an issue first so we can agree on it.
2. Fork the repository and make the change in a new branch.
3. Run the checks:

   ```
   python -I -m py_compile release.py standard_tests.py test_standard_tests.py
   python -I test_standard_tests.py
   ```

4. If you changed CI, CD or CO, try it on a small throwaway app and say what you ran.
5. Open a pull request that says what changed, why, and how you tested it.

## Keep it simple

- Plain words and short steps.
- Python standard library only, for version 3.10 and newer.
- The pipeline never contacts a server. Keep it that way.
- Never weaken a safety rule (what is never copied, backups, the checks before CD and CO) to make a run pass.

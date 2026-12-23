# Contributing

Bug reports and small, focused pull requests are welcome.

Before opening a pull request:

```sh
python3 tests/test_yes_af.py
./build.sh && build/Yes-af.app/Contents/MacOS/YesAf --selftest
```

- Keep the hub to the Python standard library, and working on Python 3.9.
- Add a test for a change in behaviour.
- Use made-up data in tests and examples.

Contributions are accepted under the Apache-2.0 licence.

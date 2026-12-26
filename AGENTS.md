# bquic

Design: [PLAN.md](PLAN.md). Blood is new and not like Rust: read `blood guide language` first.

```sh
blood test pkg/bquic/varint_tests.blood  # one file
blood check && blood lint pkg
blood test && blood test --release
```

CI is Linux only, so run these on macOS before opening a PR.

- Engine functions have `needs {}`: time and seeds are arguments. No C code, no unsafe; only `bquic.io` calls libc, for four functions.
- Peer input must never trap. Indexing, slicing, `+ - *`, `assert` and `requires` all trap, even in release: check lengths, use `checked_add`, return a typed failure.
- Cap every buffer a peer can grow. Use `std.SecureMap` for keys a peer chooses.
- Cite the RFC section in docs. Tests must catch a realistic bug.
- Mark every item `pub` or `priv`: bare items are public.

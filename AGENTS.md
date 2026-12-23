# Working on bquic

Read [PLAN.md](PLAN.md) first: it is the approved design. Blood is new and not like Rust, so also read `blood guide language`, `blood guide packages` and `blood guide testing`.

## Commands

```sh
blood pkg fetch                    # once per machine, or if a command asks for it
blood test pkg/bquic/varint.blood  # inner loop: the tests beside one file
blood check
blood lint pkg                     # plain `blood lint` also reports on our dependencies
blood test                         # debug
blood test --release
blood pkg lock                     # after changing deps; commit package.lock
```

CI runs the fetch, check, lint and both full test runs on Linux only. Run them on macOS yourself before opening a PR. `blood lint` fails on warnings but not on advice: fix both. On Linux, a `TLS definition ... mismatches non-TLS reference` link error means LLD is missing.

## Layout

- `workspace.blood`: members and the pinned Blood version. CI reads the pin from here.
- `pkg/bquic`: package and namespace `bquic`, the engine.
- `pkg/bquic/io`: package and namespace `bquic.io`, the UDP driver. It depends on the engine, never the reverse.
- `foo_tests.blood` sits beside `foo.blood`.

People add a folder with `blood pkg add github:deepso7/bquic --path pkg/bquic` (the driver also needs `--name bquic.io`), so moving one breaks them.

## Rules

- **Engine functions have `needs {}`.** Time and seeds are arguments. The `.Fs` in the manifests is there only because `tls` declares it.
- **No C and no unsafe.** No `ffi`, `allow_ffi` or `std.Unsafe`.
- **Peer input must never trap.** Indexing, slicing and `+ - *` trap even in release builds. Check lengths before reading, and use `checked_add` and friends on anything a peer controls. Don't guard peer input with `assert` or `requires`: they trap too. Return `Option` or a typed failure.
- **Cap every buffer a peer can grow:** CRYPTO data, reassembly gaps, ACK ranges, connection IDs, streams, events. Use `std.SecureMap` for keys a peer chooses, because `Map` is not safe against hash flooding.
- **Cite the RFC section** in the doc of anything that implements one, such as `RFC 9000 section 16`.
- **Tests must catch a realistic regression.** Prefer RFC vectors, exact boundaries, truncated input and `verify.property`. Break the code to see the test fail.
- Mark each item `pub` or `priv`: bare items are public today.
- Widen `caps` only in the change that needs it.
- Update the status table in `README.md` when a milestone moves.

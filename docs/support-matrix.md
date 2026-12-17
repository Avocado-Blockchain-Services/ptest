# ptest NG support matrix

Support labels are evidence levels, not guesses:

| Area | Current level | Boundary |
| --- | --- | --- |
| Local CLI, non-TTY use | Implemented in the NG runtime | Verify with the integrated chain gate |
| Pytest/Vitest basic serial profiles | Enumerated implementation candidates | Each exact runner tuple needs positive and negative native evidence |
| Advanced selection and baseline promotion | Unverified | Requires advanced-capability adoption evidence |
| Independent pytest adoption | Blocked-unverified | Public immutable checkout and dependency setup still need an authorized run |
| Independent Vitest adoption | Blocked-unverified | Public immutable checkout, Yarn availability, and lifecycle disclosure still need an authorized run |
| Jest runner (29+) | Implemented; smoke-tested on next.js `examples/with-jest` (Jest 29.7, `next/jest`, admitted exclusively) | Bounded `--maxWorkers` admission and TypeScript configs still need a real-project run |
| `ptest optimize` | Smoke-tested on pytest (ptest's own suite), Vitest (a client monorepo web child) and Jest (`examples/with-jest`) | Multi-project Vitest/Jest configs are refused, not supported |
| Linux local filesystem | Observed platform scope | Only the measured runner/launcher tuple is supported |
| macOS (arm64, x86_64) | Release bundles built and validated; unverified on real hardware | Repeat the install/lifecycle/adapter matrix on actual macOS |
| Windows, hosted services, cloud APIs | Out of scope for v1 | ptest remains local-only |
| Coding-agent TUIs | Generic CLI compatibility only | No provider API or agent launcher is required or implied |

An unavailable or failed check stays visible in the acceptance JSON. It is not
silently upgraded to “supported” by a version string or a static pattern.

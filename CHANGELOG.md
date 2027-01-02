# Changelog

## [0.3.19](https://github.com/aakash1552005/rerunner/compare/v0.3.18...v0.3.19) (2027-01-02)


### Features

* **metrics:** export cassette statistics to SQLite ([#311](https://github.com/aakash1552005/rerunner/issues/311)) ([851e923](https://github.com/aakash1552005/rerunner/commit/851e92333a7d828b705dad994873714a37e3cfbb))


### Bug Fixes

* **ci:** dispatch release workflow for PyPI Trusted Publishing ([#300](https://github.com/aakash1552005/rerunner/issues/300)) ([e0c6ed5](https://github.com/aakash1552005/rerunner/commit/e0c6ed5f2660078292b13d99c6a1a48fd8f3ac35))
* **patchers:** preserve aiohttp replay stream and timeout semantics ([#312](https://github.com/aakash1552005/rerunner/issues/312)) ([490257d](https://github.com/aakash1552005/rerunner/commit/490257df352cd0e9ae1d6f1dc76537c755872943))

## [0.3.18](https://github.com/aakash1552005/rerunner/compare/v0.3.17...v0.3.18) (2027-01-02)


### Features

* **chaos:** deterministic offline fault injection for agent resilience ([#292](https://github.com/aakash1552005/rerunner/issues/292)) ([0afbfd8](https://github.com/aakash1552005/rerunner/commit/0afbfd8a29eab7f48f3940aa274de289bdf387b0))
* **cli:** add replay-test watch mode ([#298](https://github.com/aakash1552005/rerunner/issues/298)) ([ea9f17e](https://github.com/aakash1552005/rerunner/commit/ea9f17e9e108f4662a127f5b8fb4bcf58ecd9fdf))
* **integrations:** record and replay OpenAI Agents SDK workflows ([#289](https://github.com/aakash1552005/rerunner/issues/289)) ([76a641e](https://github.com/aakash1552005/rerunner/commit/76a641e5314660b77af9ec9435178de1ec1d2da5))
* **integrations:** record and replay scoped PydanticAI OpenAI Chat runs ([#299](https://github.com/aakash1552005/rerunner/issues/299)) ([4295f05](https://github.com/aakash1552005/rerunner/commit/4295f059d35ae356b3b8ccfdea2342cfedeaee0e))
* **proxy:** add --allow-host and --deny-host filtering to rerunner serve ([#261](https://github.com/aakash1552005/rerunner/issues/261)) ([419d622](https://github.com/aakash1552005/rerunner/commit/419d6227eb08ac4ed527e0d3747fc03eb5eb49f3))


### Bug Fixes

* **cli:** filter cassettes by model identifier instead of prompt text ([#286](https://github.com/aakash1552005/rerunner/issues/286)) ([eba4b37](https://github.com/aakash1552005/rerunner/commit/eba4b375ec652aca3a1d30428003ec006486b948))
* **examples:** back off on HTTP 503 during chaos replay ([#284](https://github.com/aakash1552005/rerunner/issues/284)) ([434b652](https://github.com/aakash1552005/rerunner/commit/434b6527ec87ef80a9c59ab0c46853f52ef41e97))
* **examples:** isolate offline OpenAI quickstart from proxy settings ([#272](https://github.com/aakash1552005/rerunner/issues/272)) ([211a938](https://github.com/aakash1552005/rerunner/commit/211a9385a4778544289fbc6c2b8b90fac3cc54e9))
* **pytest:** merge compressed worker cassette shards on session finish ([#287](https://github.com/aakash1552005/rerunner/issues/287)) ([21808d2](https://github.com/aakash1552005/rerunner/commit/21808d2591ab306baf761421c1381ef439346b08))
* **setup:** validate Codex TOML before updating MCP config ([#288](https://github.com/aakash1552005/rerunner/issues/288)) ([d9b387f](https://github.com/aakash1552005/rerunner/commit/d9b387f206a52f8c885a4a7c833de1207c28fc44))


### Documentation

* **cli:** show how to enable shell completion ([#285](https://github.com/aakash1552005/rerunner/issues/285)) ([2e68f43](https://github.com/aakash1552005/rerunner/commit/2e68f43354fb91331248f4ed0e6188279a3cb68d))
* **rfc:** propose deterministic realtime WebSocket replay ([#294](https://github.com/aakash1552005/rerunner/issues/294)) ([b9cc1cf](https://github.com/aakash1552005/rerunner/commit/b9cc1cf4ed408c8fe0cff5b0d07dfc227b5be369))

## [0.3.17](https://github.com/aakash1552005/rerunner/compare/v0.3.16...v0.3.17) (2026-12-26)


### Features

* **cli:** emit SARIF for rerunner doctor cassette audits ([#262](https://github.com/aakash1552005/rerunner/issues/262)) ([fe31b76](https://github.com/aakash1552005/rerunner/commit/fe31b76ba111961cba32de3c03c06c6dc68d9cd7))
* **cli:** report cassette health and usage across directories ([#264](https://github.com/aakash1552005/rerunner/issues/264)) ([2f6be44](https://github.com/aakash1552005/rerunner/commit/2f6be44d66932737bbea2d0f71730aa0f0b14ecc))
* **eval:** export chat interactions to a Hugging Face Dataset ([#268](https://github.com/aakash1552005/rerunner/issues/268)) ([7be1214](https://github.com/aakash1552005/rerunner/commit/7be1214819e96a46abef42417144ef048aa7c24d))
* **integrations:** record and replay Mistral chat with the Python SDK ([#265](https://github.com/aakash1552005/rerunner/issues/265)) ([fde456b](https://github.com/aakash1552005/rerunner/commit/fde456b524544422987d52091d463083d6171991))
* **integrations:** record and replay Ollama clients and NDJSON streams ([#263](https://github.com/aakash1552005/rerunner/issues/263)) ([d3dcec4](https://github.com/aakash1552005/rerunner/commit/d3dcec48d6691c483d2c661d20dcc739ca7cb222))
* **reports:** search trace payloads and compare token usage offline ([#267](https://github.com/aakash1552005/rerunner/issues/267)) ([a0f7009](https://github.com/aakash1552005/rerunner/commit/a0f700976a1acdf1c3c528c0f27fd0854970538b))


### Bug Fixes

* **stats:** include prompt cache writes and reads in cost estimates ([#270](https://github.com/aakash1552005/rerunner/issues/270)) ([0081715](https://github.com/aakash1552005/rerunner/commit/0081715e50af9bfcdb2ed473b890236243bbd4ca))

## [0.3.16](https://github.com/aakash1552005/rerunner/compare/v0.3.15...v0.3.16) (2026-12-22)


### Features

* **otel:** export measured tool latency and GenAI usage over OTLP/HTTP ([#253](https://github.com/aakash1552005/rerunner/issues/253)) ([2455e33](https://github.com/aakash1552005/rerunner/commit/2455e330f097fbd256b719e103e1e83bc4b8cb5b))
* **proxy:** add --har export option to RerunnerProxyServer and CLI ([#255](https://github.com/aakash1552005/rerunner/issues/255)) ([83f2b0b](https://github.com/aakash1552005/rerunner/commit/83f2b0b8a61ebb6d329bf1dc5c57bfa61c32282a))
* **sanitizer:** support custom patterns in pyproject.toml and rerunner.toml ([#251](https://github.com/aakash1552005/rerunner/issues/251)) ([5ca3a29](https://github.com/aakash1552005/rerunner/commit/5ca3a293095b0b4f98d9c60f16bea9fe830dd2ee))


### Bug Fixes

* **patchers:** preserve request options in requests and aiohttp patchers and add unit tests ([#246](https://github.com/aakash1552005/rerunner/issues/246)) ([41cbce1](https://github.com/aakash1552005/rerunner/commit/41cbce18cbb8ec08188398f286c478eb8fab7812))
* **side-effects:** match sanitized arguments and redact recorded tool errors ([#248](https://github.com/aakash1552005/rerunner/issues/248)) ([6a1a1bd](https://github.com/aakash1552005/rerunner/commit/6a1a1bda128891a3d84434ff15b1cce13b2e1bab))


### Performance Improvements

* **storage:** stream compressed cassettes through incremental JSONL parsing ([#252](https://github.com/aakash1552005/rerunner/issues/252)) ([641edf7](https://github.com/aakash1552005/rerunner/commit/641edf7eba5ca7ac505fea3e6159d65abba5af6a))

## [0.3.15](https://github.com/aakash1552005/rerunner/compare/v0.3.14...v0.3.15) (2026-12-20)


### Bug Fixes

* **cli:** let verify check every cassette in a directory ([#240](https://github.com/aakash1552005/rerunner/issues/240)) ([150953d](https://github.com/aakash1552005/rerunner/commit/150953d06e0aae69da8829662fcf1e621c05eafd))
* **cli:** verify integrity, report real PII status, and escape markup in rerunner tui ([#245](https://github.com/aakash1552005/rerunner/issues/245)) ([5631269](https://github.com/aakash1552005/rerunner/commit/56312695b29099943a1115f29fd1f4f8d4512fed))
* **mcp:** replay through the fork step and sanitize recorded tool calls ([#244](https://github.com/aakash1552005/rerunner/issues/244)) ([1b72eae](https://github.com/aakash1552005/rerunner/commit/1b72eae90adef3677168a72f8fe30b0df10c6bec))
* **sanitizer:** redact URL credentials and sensitive fields on replay ([#242](https://github.com/aakash1552005/rerunner/issues/242)) ([ced8e0b](https://github.com/aakash1552005/rerunner/commit/ced8e0bcc75e833b395807c665153bd5da9579fb))
* **side-effects:** restore replay state after nested cassette sessions ([#241](https://github.com/aakash1552005/rerunner/issues/241)) ([ae05bad](https://github.com/aakash1552005/rerunner/commit/ae05badd5c607ee32c5693f092391d64c57517db))
* **transport:** preserve non-UTF-8 bodies in buffered HTTP recordings ([#243](https://github.com/aakash1552005/rerunner/issues/243)) ([5a653ff](https://github.com/aakash1552005/rerunner/commit/5a653ff8e3066510fa65bf0f18beccdafe0bcce7))

## [0.3.14](https://github.com/aakash1552005/rerunner/compare/v0.3.13...v0.3.14) (2026-12-19)


### Bug Fixes

* **examples:** replay the agent flight and Anthropic stream from disk ([#238](https://github.com/aakash1552005/rerunner/issues/238)) ([6c92507](https://github.com/aakash1552005/rerunner/commit/6c925076b52dbf052c459c669b364b9050eeaf07))
* **integrations:** clear proxy mounts and handle timeout=None in wrap_openai ([#235](https://github.com/aakash1552005/rerunner/issues/235)) ([bed1b0d](https://github.com/aakash1552005/rerunner/commit/bed1b0d8c8f3737eb4e2d67e741d06554531f34e))


### Documentation

* fix nonexistent CLI and pytest flags in docs ([#237](https://github.com/aakash1552005/rerunner/issues/237)) ([79b48f8](https://github.com/aakash1552005/rerunner/commit/79b48f88db70dd000fb44fd90f323154ec3d7a04))

## [0.3.13](https://github.com/aakash1552005/rerunner/compare/v0.3.12...v0.3.13) (2026-12-18)


### Bug Fixes

* **eval:** slice HuggingFace context by last user message index ([#231](https://github.com/aakash1552005/rerunner/issues/231)) ([078c9e5](https://github.com/aakash1552005/rerunner/commit/078c9e543e4c25b238373060df07f6aed16822f6))
* **packaging:** derive __version__ from metadata and pyproject.toml ([#233](https://github.com/aakash1552005/rerunner/issues/233)) ([b1a6149](https://github.com/aakash1552005/rerunner/commit/b1a61493fefa5d80af1cc9647ca2be44cd616e7c))
* **scaffold:** emit with rerunner.replay() context manager instead of decorator ([#232](https://github.com/aakash1552005/rerunner/issues/232)) ([26b801a](https://github.com/aakash1552005/rerunner/commit/26b801a92e530651ca08e7a8e296a5cec980debb))

## [0.3.12](https://github.com/aakash1552005/rerunner/compare/v0.3.11...v0.3.12) (2026-12-15)


### Documentation

* **examples:** add visual Before vs After live demo and README guide ([f2ba7db](https://github.com/aakash1552005/rerunner/commit/f2ba7dba8d94d62962a4849874db685a4ab1997a))

## [0.3.11](https://github.com/aakash1552005/rerunner/compare/v0.3.10...v0.3.11) (2026-12-15)


### Bug Fixes

* record and replay the official Gemini SDK client offline ([#189](https://github.com/aakash1552005/rerunner/issues/189)) ([54b0376](https://github.com/aakash1552005/rerunner/commit/54b0376747baa68cf1373922230e2b36d4a2e99a))

## [0.3.10](https://github.com/aakash1552005/rerunner/compare/v0.3.9...v0.3.10) (2026-12-13)


### Features

* **cli:** add --watch mode to rerunner doctor ([#194](https://github.com/aakash1552005/rerunner/issues/194)) ([769c919](https://github.com/aakash1552005/rerunner/commit/769c91930431387d1378955a56911653582d6712))
* **cli:** add filter and split commands for large cassettes ([#209](https://github.com/aakash1552005/rerunner/issues/209)) ([9eb7a53](https://github.com/aakash1552005/rerunner/commit/9eb7a53bd12eb313f1b5be284a6e07c999862810))
* **cli:** add shell completion script generator for bash, zsh, fish, and powershell ([#193](https://github.com/aakash1552005/rerunner/issues/193)) ([c856815](https://github.com/aakash1552005/rerunner/commit/c85681537817af1f5cee077fa6373bbec0d26165))
* **cli:** add table, json and csv output to stats ([#197](https://github.com/aakash1552005/rerunner/issues/197)) ([#206](https://github.com/aakash1552005/rerunner/issues/206)) ([6e7693f](https://github.com/aakash1552005/rerunner/commit/6e7693f751a1445e211973f88bc543e841e5e317))
* **fuzz:** add deterministic cassette fault injection and terminal stream aborts ([#190](https://github.com/aakash1552005/rerunner/issues/190)) ([2757129](https://github.com/aakash1552005/rerunner/commit/2757129cab9cc1ccc5a8549146237f4f2e8c6b31))
* **integrations:** add LlamaIndex record and replay wrappers ([#210](https://github.com/aakash1552005/rerunner/issues/210)) ([389a6b4](https://github.com/aakash1552005/rerunner/commit/389a6b4a189241fbf1f34ad322a769a26f1c881f))
* **pytest:** add strict-order cassette replay flag ([#211](https://github.com/aakash1552005/rerunner/issues/211)) ([a34f2c4](https://github.com/aakash1552005/rerunner/commit/a34f2c4e88963642c1535b54235491e7566bcdbb))


### Bug Fixes

* **ci:** replace Bandit B101 asserts in llamaindex and set COLUMNS=200 in stats test ([#212](https://github.com/aakash1552005/rerunner/issues/212)) ([c99c9b7](https://github.com/aakash1552005/rerunner/commit/c99c9b7d9ae0bfe01380fb7f220e216cd6bd4f38))
* **ci:** replace pull_request_target github-script in pr-readiness workflow ([#205](https://github.com/aakash1552005/rerunner/issues/205)) ([4e5eaec](https://github.com/aakash1552005/rerunner/commit/4e5eaecc0f113a8e34c827a21e8f49acdbb3d295))


### Documentation

* add CI caching and cassette migration guide ([#208](https://github.com/aakash1552005/rerunner/issues/208)) ([5dff782](https://github.com/aakash1552005/rerunner/commit/5dff7824e6486a56dc4bd6edeb1b25975fb5668e))

## [0.3.9](https://github.com/aakash1552005/rerunner/compare/v0.3.8...v0.3.9) (2026-12-04)


### Features

* **openai:** support Responses API streaming token accounting ([#187](https://github.com/aakash1552005/rerunner/issues/187)) ([dffbdf7](https://github.com/aakash1552005/rerunner/commit/dffbdf7873f7085151fea8f7863dbb66f33c6ad1))

## [0.3.8](https://github.com/aakash1552005/rerunner/compare/v0.3.7...v0.3.8) (2026-12-03)


### Features

* **cli:** color added and removed cassette steps ([#185](https://github.com/aakash1552005/rerunner/issues/185)) ([ac2127f](https://github.com/aakash1552005/rerunner/commit/ac2127fe48bfc61844fdcd3c0e93945d60a25480)), closes [#171](https://github.com/aakash1552005/rerunner/issues/171)
* **eval:** generate concurrent synthetic HTTP replay workloads ([#184](https://github.com/aakash1552005/rerunner/issues/184)) ([08778d7](https://github.com/aakash1552005/rerunner/commit/08778d7550c455323914fee85a74dfa402c103f7))

## [0.3.7](https://github.com/aakash1552005/rerunner/compare/v0.3.6...v0.3.7) (2026-12-02)


### Features

* **ci:** detect recorded cost regressions ([#180](https://github.com/aakash1552005/rerunner/issues/180)) ([806ac43](https://github.com/aakash1552005/rerunner/commit/806ac43df7d246d287ffa30b66b24192a04e30e3))

## [0.3.6](https://github.com/aakash1552005/rerunner/compare/v0.3.5...v0.3.6) (2026-11-27)


### Features

* **cli:** support deterministic cassette pseudonymization ([#98](https://github.com/aakash1552005/rerunner/issues/98)) ([#145](https://github.com/aakash1552005/rerunner/issues/145)) ([12bb9d5](https://github.com/aakash1552005/rerunner/commit/12bb9d57bdde5803c968a963f2acaa2a6a4ac531))

## [0.3.5](https://github.com/aakash1552005/rerunner/compare/v0.3.4...v0.3.5) (2026-11-20)


### Features

* **ci:** Automated Cost & Latency Savings Reporter for GitHub Actions Summary ([#132](https://github.com/aakash1552005/rerunner/issues/132)) ([#143](https://github.com/aakash1552005/rerunner/issues/143)) ([e79d77e](https://github.com/aakash1552005/rerunner/commit/e79d77e8bc427a8da415d40a4fcdd31bf154a290))

## [0.3.4](https://github.com/aakash1552005/rerunner/compare/v0.3.3...v0.3.4) (2026-11-16)


### Features

* Add Groq SDK integration with sync and async replay ([#135](https://github.com/aakash1552005/rerunner/issues/135)) ([0c7b4c5](https://github.com/aakash1552005/rerunner/commit/0c7b4c5e1c7c5bbf6c79d73211143aff88b7448e))

## [0.3.3](https://github.com/aakash1552005/rerunner/compare/v0.3.2...v0.3.3) (2026-11-15)


### Features

* **cli:** add --verify-all strict integrity check to rerunner merge ([#127](https://github.com/aakash1552005/rerunner/issues/127)) ([b02f31b](https://github.com/aakash1552005/rerunner/commit/b02f31b047cd56538dd74f270c4fe10ccd4c765e))
* **cli:** add summary-only cassette audits to doctor ([#48](https://github.com/aakash1552005/rerunner/issues/48)) ([#130](https://github.com/aakash1552005/rerunner/issues/130)) ([a4f75b3](https://github.com/aakash1552005/rerunner/commit/a4f75b35e413c6c65041d8ec254eb21fdf731841))
* **config:** load default options from [tool.rerunner] in pyproject.toml ([#126](https://github.com/aakash1552005/rerunner/issues/126)) ([7906641](https://github.com/aakash1552005/rerunner/commit/7906641cb47bfa3d2df5f5e445409e5c342746e9))
* **cost:** support Anthropic prompt-caching token discounts in model pricing (closes [#107](https://github.com/aakash1552005/rerunner/issues/107)) ([#128](https://github.com/aakash1552005/rerunner/issues/128)) ([c17727f](https://github.com/aakash1552005/rerunner/commit/c17727f173f784cd7f0e1f8275990ac8853d618f))
* **integrations:** add 1-line wrap_together_client wrapper ([#124](https://github.com/aakash1552005/rerunner/issues/124)) ([12e2bb0](https://github.com/aakash1552005/rerunner/commit/12e2bb062e8695c8df610e012a55faa6d2daafd0))
* **integrations:** add DeepSeek client wrapper ([#121](https://github.com/aakash1552005/rerunner/issues/121)) ([6fc5649](https://github.com/aakash1552005/rerunner/commit/6fc5649701d9c21b59c39a0ac7d57a73e3c9b490))
* **proxy:** add configurable CORS headers to rerunner serve ([#123](https://github.com/aakash1552005/rerunner/issues/123)) ([be4601d](https://github.com/aakash1552005/rerunner/commit/be4601d03c112ae5ce9a5a9a861827133a7361bd))
* **pytest:** automatic pytest-xdist worker cassette shard merge hook (closes [#108](https://github.com/aakash1552005/rerunner/issues/108)) ([#129](https://github.com/aakash1552005/rerunner/issues/129)) ([507a73f](https://github.com/aakash1552005/rerunner/commit/507a73f3ad086e8582a2062a6aac1c11eaddbebc))
* **setup:** add Windsurf and Cline MCP targets to rerunner setup ([#125](https://github.com/aakash1552005/rerunner/issues/125)) ([d846d1d](https://github.com/aakash1552005/rerunner/commit/d846d1d4343034e370a89f41338b8f24d79086ac))


### Documentation

* **readme:** update release badge, CLI reference, and pre-commit tag for v0.3.2 ([#119](https://github.com/aakash1552005/rerunner/issues/119)) ([669f73d](https://github.com/aakash1552005/rerunner/commit/669f73db337e42f5bd929f14726a26987adafdc2))

## [0.3.2](https://github.com/aakash1552005/rerunner/compare/v0.3.1...v0.3.2) (2026-11-12)


### Features

* add cassette security pre-commit hook ([#46](https://github.com/aakash1552005/rerunner/issues/46)) ([#65](https://github.com/aakash1552005/rerunner/issues/65)) ([367fd9a](https://github.com/aakash1552005/rerunner/commit/367fd9a92a22c9f0db1966a257294309628ba120))
* **cli:** add '--json' output flag to 'rerunner stats' (closes [#43](https://github.com/aakash1552005/rerunner/issues/43)) ([#50](https://github.com/aakash1552005/rerunner/issues/50)) ([be0b8bc](https://github.com/aakash1552005/rerunner/commit/be0b8bc206b38f2e187c9f6f9b9b579cb8f323fa))
* **cli:** add export-eval command for fine-tuning and benchmark datasets ([2af0997](https://github.com/aakash1552005/rerunner/commit/2af0997c96053c484208e8e72c76fbcf41a4c2d4))
* **enterprise:** add model pricing, ignore-fields, cassette merge, auto-naming, and nightly mutmut ([#93](https://github.com/aakash1552005/rerunner/issues/93)) ([5b40039](https://github.com/aakash1552005/rerunner/commit/5b40039889c0c67554bf20412e05672394113cdd))
* **integrations:** add BaseProviderAdapter protocol and unified rerunner.wrap API ([f4c90cf](https://github.com/aakash1552005/rerunner/commit/f4c90cf3fda92bfe70ed9b8c0dc0741a8ccad4d0))
* **integrations:** add LangGraph multi-agent checkpointer, justfile, and contributor scaffolding ([a9802ca](https://github.com/aakash1552005/rerunner/commit/a9802caab8551d81648545d24400631e6dbb16bf))
* **integrations:** add wrap_cohere for the Cohere SDK (closes [#59](https://github.com/aakash1552005/rerunner/issues/59)) ([#68](https://github.com/aakash1552005/rerunner/issues/68)) ([32ecb11](https://github.com/aakash1552005/rerunner/commit/32ecb11fa8998ed82951d2604ec6030fb8cc941f))
* **matcher:** add semantic drift tolerant replay matching via embeddings and cosine similarity (resolves [#35](https://github.com/aakash1552005/rerunner/issues/35)) ([0cba454](https://github.com/aakash1552005/rerunner/commit/0cba454a763dd1afe0347413ec512ad139bfa698))
* **mcp:** add stdio MCP server, setup wizard, and agent plugins ([#91](https://github.com/aakash1552005/rerunner/issues/91)) ([6a2e9c2](https://github.com/aakash1552005/rerunner/commit/6a2e9c2164f26a259880e34320d8bd0e584db79d))
* **moat:** add requests/aiohttp patchers, Pseudonymizer, Ed25519+Merkle signing, and cached remote storage ([#95](https://github.com/aakash1552005/rerunner/issues/95)) ([ea64efa](https://github.com/aakash1552005/rerunner/commit/ea64efa69716bef7ccd3e57fab8a699d338dd2b2))
* **proxy:** add rerunner serve proxy, trace viewer, sticky PR bot, and conformance tests ([#92](https://github.com/aakash1552005/rerunner/issues/92)) ([056b8ef](https://github.com/aakash1552005/rerunner/commit/056b8ef344d5579fd8943d81d7402d6ecc077ff4))
* **reports:** add standalone HTML cost & token savings report generator (closes [#44](https://github.com/aakash1552005/rerunner/issues/44)) ([aff8663](https://github.com/aakash1552005/rerunner/commit/aff86632e16075b90ed3a47a54aaa7b1f37dee27))
* **sanitizer:** add optional Sether PII redaction backend ([ee90675](https://github.com/aakash1552005/rerunner/commit/ee906759bf1dc5f1eed2513904378d2e2a202b28))
* **sanitizer:** support custom regex patterns via RERUNNER_REDACT_PATTERNS (closes [#49](https://github.com/aakash1552005/rerunner/issues/49)) ([#51](https://github.com/aakash1552005/rerunner/issues/51)) ([30a2b6a](https://github.com/aakash1552005/rerunner/commit/30a2b6a5bfe86b81601c35a188fd8f31dcb6ff51))


### Bug Fixes

* resolve core URI/CLI/plugin bugs and harden CI architecture boundaries ([#90](https://github.com/aakash1552005/rerunner/issues/90)) ([77b87d0](https://github.com/aakash1552005/rerunner/commit/77b87d0a2a2d86d66870a481b6dfc8255caed363))
* **sanitizer:** ensure Presidio operator placeholders match canonical redaction and fallback rules ([aa071e8](https://github.com/aakash1552005/rerunner/commit/aa071e879d49bc85a21bc7f3bbc20a9c55f68013))
* **sanitizer:** keep records whose keys sanitize to the same placeholder ([31ccfda](https://github.com/aakash1552005/rerunner/commit/31ccfda0f45f0ace77db996ad9a88b8c3eea9b98))
* **sanitizer:** redact split stream values and preserve colliding keys ([7aefa2e](https://github.com/aakash1552005/rerunner/commit/7aefa2e363139509b44eef20596cd6050f2d11af))
* **sanitizer:** redact values split across streamed chunks ([27b1ecf](https://github.com/aakash1552005/rerunner/commit/27b1ecfb94ed71fbe29c6229b5e412a89287794a))
* **security:** use parsed URL hostname checks in otel provider detection ([#97](https://github.com/aakash1552005/rerunner/issues/97)) ([dd2dd67](https://github.com/aakash1552005/rerunner/commit/dd2dd67ba1ca62854b80c4c5729b61fd2632b7ad))
* **types:** resolve strict mypy issues and bandit SAST warnings ([0f3cba9](https://github.com/aakash1552005/rerunner/commit/0f3cba9f043eaba4d9a78a40fb01d6b92e1d46f8))


### Performance Improvements

* **sanitizer:** bound the rescan when settling streamed chunks ([2afa2a4](https://github.com/aakash1552005/rerunner/commit/2afa2a4ddee333926da188db5ffea10b67bb71b0))
* **sanitizer:** confirm settle points that end in a redacted value ([f1800c8](https://github.com/aakash1552005/rerunner/commit/f1800c8efccd0cc36b791dc481ae8a04eaec6297))


### Documentation

* add latency & cost benchmarks and runnable examples gallery ([075b46e](https://github.com/aakash1552005/rerunner/commit/075b46e62cc504d8d882d9bb5a6ce1781de1db7e))
* **authors:** recognize community contributor [@emorilebo](https://github.com/emorilebo) for Sether PII backend (PR [#37](https://github.com/aakash1552005/rerunner/issues/37)) ([65c3bb7](https://github.com/aakash1552005/rerunner/commit/65c3bb7456fe784d336c11e72476eefdc4ff0a13))
* **examples:** add CrewAI multi-agent integration example and tutorial ([#42](https://github.com/aakash1552005/rerunner/issues/42)) ([#58](https://github.com/aakash1552005/rerunner/issues/58)) ([78d43a4](https://github.com/aakash1552005/rerunner/commit/78d43a420aac6e73271db698ab36e1ae3cff2404))
* **launch:** add MkDocs Material site, benchmark SVGs, localized READMEs, release-please, and CodeQL ([#94](https://github.com/aakash1552005/rerunner/issues/94)) ([3119ba0](https://github.com/aakash1552005/rerunner/commit/3119ba016a184f3b670b23c53d74aaf8ae8b1482))
* **readme:** highlight interactive TUI flight deck, Azure Blob and AWS Bedrock ([b9a4a54](https://github.com/aakash1552005/rerunner/commit/b9a4a54f384ead90ba76d38b0f6281f5edb29d9e))

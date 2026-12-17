# Changelog

## [4.2.0](https://github.com/CybercentreCanada/howler/compare/api-v4.1.0...api-v4.2.0) (2026-12-17)


### Features

* **api:** Howler AI Integration ([#702](https://github.com/CybercentreCanada/howler/issues/702)) ([f609350](https://github.com/CybercentreCanada/howler/commit/f609350a6d9d4a0c2a1a93ba62b67e47661923dd))
* **api:** implement post write hook ([#871](https://github.com/CybercentreCanada/howler/issues/871)) ([66fbf21](https://github.com/CybercentreCanada/howler/commit/66fbf21f4c80c39521350b1c697d5ba5e77a9e57))
* **api:** updating validation of actions with pydantic ([#701](https://github.com/CybercentreCanada/howler/issues/701)) ([62955d1](https://github.com/CybercentreCanada/howler/commit/62955d1a1e7681ddc8e68d53c760602a587a5f15))
* **api:** validate annotation links and descriptors ([#862](https://github.com/CybercentreCanada/howler/issues/862)) ([7c8c46e](https://github.com/CybercentreCanada/howler/commit/7c8c46ecf57097a4c634bc9599265a56faf3403b))
* **client,api:** added elasticsearch scroll support ([#652](https://github.com/CybercentreCanada/howler/issues/652)) ([2d7cf10](https://github.com/CybercentreCanada/howler/commit/2d7cf109e34e324c659d1eef6d2ff34e098db7c0))
* migrating to basedpyright from pyright ([#876](https://github.com/CybercentreCanada/howler/issues/876)) ([9391080](https://github.com/CybercentreCanada/howler/commit/93910808a869d4aa66e60bf93f8c6a8c24df6711))
* **sentinel:** update sentinel plugin to use cases ([#687](https://github.com/CybercentreCanada/howler/issues/687)) ([3a119f4](https://github.com/CybercentreCanada/howler/commit/3a119f4694918faa36c652a4a27c8adf7a6961b1))
* **ui,api:** notification for analytics ([#727](https://github.com/CybercentreCanada/howler/issues/727)) ([8eb3d4d](https://github.com/CybercentreCanada/howler/commit/8eb3d4de98b0ad019ff5b32eb230535ff48162d4))


### Bug Fixes

* **api:** fixed not passing refresh parameter in hit api ([dc9523c](https://github.com/CybercentreCanada/howler/commit/dc9523c06755a22f709f3ca9eab466d2f93fc682))
* **api:** harden notebook link validation and template rendering ([#864](https://github.com/CybercentreCanada/howler/issues/864)) ([edc13b2](https://github.com/CybercentreCanada/howler/commit/edc13b2f94a6b7e694afc9cbe323b0548e0d001a))
* **api:** paginate retention sweep and enforce single leader ([#893](https://github.com/CybercentreCanada/howler/issues/893)) ([e767298](https://github.com/CybercentreCanada/howler/commit/e7672987a573bb76b97ce9f7a3fd7105e908e701))
* **api:** remove deprecated use of optional ([b9901f7](https://github.com/CybercentreCanada/howler/commit/b9901f7141888d7c831490d9f4356da8a8cf3222))
* **api:** remove deprecated use of union ([121a529](https://github.com/CybercentreCanada/howler/commit/121a52943fb29866261dd0eafa9671ba784e49cb))
* **api:** respect field case sensitivity and negative ranges in lucene service ([#813](https://github.com/CybercentreCanada/howler/issues/813)) ([c62648b](https://github.com/CybercentreCanada/howler/commit/c62648b72244a00a82c43bd4f5aff006e96efdf3))
* avoid caching etags from failed responses ([9185ca3](https://github.com/CybercentreCanada/howler/commit/9185ca37107e7d06cba47cf4d081632a66597244))
* remove sticky pull requests pr comment ([#728](https://github.com/CybercentreCanada/howler/issues/728)) ([ca54427](https://github.com/CybercentreCanada/howler/commit/ca5442796b626ab38194d7c165a72be3a8b854a7))
* **ui:** propagate unstored fields prompt to ui ([812de1d](https://github.com/CybercentreCanada/howler/commit/812de1db5e0f214157b208c5f3e1127417895168))


### Code Refactoring

* **api:** replace luqum dossier matching with elasticsearch named queries ([#874](https://github.com/CybercentreCanada/howler/issues/874)) ([a683193](https://github.com/CybercentreCanada/howler/commit/a683193215f399e7cd27dd0ef7b679750ce940b0))
* **api:** route hit and event writes through one post-write hook ([#860](https://github.com/CybercentreCanada/howler/issues/860)) ([68bbbb2](https://github.com/CybercentreCanada/howler/commit/68bbbb2af5416ac7219d03fe46c4cea815e13af2))
* **ui,api:** updated pivots to have a description ([c1b821a](https://github.com/CybercentreCanada/howler/commit/c1b821a488123c6a0247779049e73901d5917a82))


### Improvements

* **api:** updated non-hit indexes for case insensitive search ([#662](https://github.com/CybercentreCanada/howler/issues/662)) ([a0691b7](https://github.com/CybercentreCanada/howler/commit/a0691b729ac8bf0cc83cade30724a8e25a010be3))

## Changelog

The native release baseline is **v4.1.0**. This baseline is recorded in the release manifest; no generated release entry is created for it. Earlier API release notes are archived in the [historical release archive](../docs/RELEASES.md#howler-api-v410).

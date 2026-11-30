# Changelog

## [0.2.0](https://github.com/apduncan/ena-bulk-webincli/compare/v0.1.0...v0.2.0) (2026-11-30)


### ⚠ BREAKING CHANGES

* **cli:** keep a cumulative record and carry on by default
* replace legacy script with uv package scaffold

### Features

* add an accessions command writing the sheet with accessions ([677dd04](https://github.com/apduncan/ena-bulk-webincli/commit/677dd04fe7955c79a9461d2e4b87f8403382df55))
* add an opt-in --timeout for rows that never finish ([b1063ac](https://github.com/apduncan/ena-bulk-webincli/commit/b1063acd2e15e73ef2ebdaeda8461e9b24e13b80))
* add notes to TaskResult ([aea7613](https://github.com/apduncan/ena-bulk-webincli/commit/aea76139d8cfadc831e253e7890f7deafd6e6592))
* **backend:** run pinned Webin-CLI safely and parse its outcome ([6981f06](https://github.com/apduncan/ena-bulk-webincli/commit/6981f06dc8d7698ab708e0fd24ba647b7db25e91))
* **cli:** add check, validate, submit, fetch-jar and synth commands ([20c9e9f](https://github.com/apduncan/ena-bulk-webincli/commit/20c9e9f8b3910734dced4ad00fa1c2cc0a541889))
* **core:** add sheet reader, parallel engine, ledger and report ([76304df](https://github.com/apduncan/ena-bulk-webincli/commit/76304dfe171a6240c20b65457e1da6a9e10920f2))
* **reads:** add row model, manifest writer and preflight checks ([70c15a4](https://github.com/apduncan/ena-bulk-webincli/commit/70c15a42e64e024d4779eb1adde179d38099a3b6))
* **reads:** fail the local checks on FASTQ files without reads ([5ec996c](https://github.com/apduncan/ena-bulk-webincli/commit/5ec996c23f8ffa9affcd98d03dec79cdba893e5e))
* recognise rows that are already in ENA with identical files ([a9a42d2](https://github.com/apduncan/ena-bulk-webincli/commit/a9a42d2cfd85b0ff096c0be7c0a8f5570df9869d))
* show progress while checking and read data files in parallel ([61273ed](https://github.com/apduncan/ena-bulk-webincli/commit/61273ed18013f1196932fb907c0eefd3c3fc04b5))
* **synth:** add synthetic amplicon read generator ([b0b7bb3](https://github.com/apduncan/ena-bulk-webincli/commit/b0b7bb39a8b1bf522b88aee5429d16f6664ab61d))


### Bug Fixes

* **backend:** explain Webin-CLI's crash on a sample it cannot find ([2e46e97](https://github.com/apduncan/ena-bulk-webincli/commit/2e46e97d55f09c2fdfcb26e4741c99d2e186ead8))
* **backend:** never report a submission outcome without fresh evidence ([2008079](https://github.com/apduncan/ena-bulk-webincli/commit/2008079876e4d3e9201043d5359790a0ea159edd))
* **cli:** keep a cumulative record and carry on by default ([5aeec55](https://github.com/apduncan/ena-bulk-webincli/commit/5aeec5587f212d116994b4468bf2cdf51fc407da))
* close record-keeping gaps found in second review ([5539d30](https://github.com/apduncan/ena-bulk-webincli/commit/5539d30b5e3e2ef822b13ac6f97f6fc81bbc360e))
* **core:** finish engine shutdown however often it is interrupted ([18e0af6](https://github.com/apduncan/ena-bulk-webincli/commit/18e0af69a6da86a9e37ba7bf0caa997ec46bad4d))


### Build System

* replace legacy script with uv package scaffold ([5124715](https://github.com/apduncan/ena-bulk-webincli/commit/5124715e8596443f291152004e0f8339707bd569))

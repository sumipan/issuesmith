# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## Unreleased

- A non-numeric `engines.<role>.timeout_sec` (including a boolean, which used to load as `1.0`) now raises `ConfigError` naming the key path instead of a plain `ValueError` or `TypeError`.

## 0.245.4 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.

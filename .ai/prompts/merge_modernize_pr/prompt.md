# Merge modernization pull requests

Find the open PR on `chore/apply-modernize-npm-library`. Merge it only when
the Bitbucket pipeline is green and the diff stays on the modernization
allowlist. Otherwise label it for retry or humans.

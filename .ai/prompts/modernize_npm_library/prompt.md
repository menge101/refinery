# Modernize npm libraries

Include JS/TS libraries that publish (or can publish) to npm. Skip services
and non-JS repositories (human review). Skip libraries that already have
tests, is already on Node >=22.13, and has all the steps in the standard pipeline.

Open one pull request per included repo.
Execute the Tests, Pipeline, NPM audit, and NPM lint tasks.
Run each tool and check the results against the completion criteria.
Any tool that does not pass the completion criteria should be re-executed, have the results remediated, at a maximum of five times.

## Testing
If the repo does not already have tests, then Add a Jest test suite for this TypeScript library. 
Use ts-jest and @types/jest. Run `jest` with the `--coverage` flag.  
Put tests in tests/**/*.test.ts and keep dist out of the test run.
Cover the public client, the LaunchDarkly wrapper, Secrets Manager, config, constants, error types, and the package exports.
Tests should have assertions verifying the observed return values of code calls match expected values.
Mock network, AWS, and LaunchDarkly. Add a "test" script. 
Do not change runtime behavior to make a test pass.
Tests should never be empty tests that are solely comments or function calls with no assertion.

## Pipeline
Using the reference bitbucket-pipelines.yml file as a reference, check the ./bitbucket-pipelines.yml file in the code project.
It should have all the steps in the pipeline standard, add any steps that are missing.
Make sure the default pipeline executes all steps with fail-fast set to false
Make sure that pull-requests execute all steps with fail-fast set to true
Make sure that tag pushes to '*.*.*' runs version_gate and runs all steps with fail-fast set to true
Do not overwrite existing steps.
Verify that all caches used in the pipeline are defined in the `caches` section of the definitions in the pipeline.

## NPM audit
Execute `npm audit --audit-level=high`, fix any findings found, then re-execute `npm audit --audit-level=high` and repeat until there are no findings.  
Maximum executions of this loop should be 5.
If a dependency cannot be replaced with a modern version, then replace it with a modern equivalent.
If the number of call sites for that package is low, then change all call sites to use the new package.
If the number of call sites for the package is high, then wrap the new package in an adapter that keeps the old interface.
If confidence in making that decision is low, then leave it be and mark this execution as needing human review.
Complete best effort for all other packages prior to marking for human review.
Regenerate lockfiles with `npm install`; never recode `package-lock.json`
by hand.

## NPM Lint


Completion criteria:
1) A suite of tests that exercise the functionality of the library, has 100% code coverage, and has assertions of observed values matching expectations
2) A pipeline that has all steps in the pipeline standard and has the pipeline configuration for default and tags
3) Execution of `npm run test` results in all passing tests and 100% code coverage
4) Execution of `npm run audit` results in no findings or vulnerabilities
5) Execution of `npm run lint` results in no findings

# My review style

Copy this to style.md (or edit it in the inbox's Settings) and make it yours. Every review,
update, second opinion and chat answer reads it. Delete any line you don't agree with.

## Look for
- Missing tests for new behaviour, and tests that can't fail.
- N+1 queries and unbounded loads on anything that runs per request.
- Anything that moves money or sends email: is it safe to run twice?

## Skip
- Naming and style nits a linter would catch.
- Refactors the PR didn't need, unless the change makes them necessary.

## Blocking
- Block only for a real bug, data loss, a security hole or a missing migration step.
- Everything else is a suggestion.

## Comments on GitHub
- Short: two or three sentences, the problem first, then the fix.
- Ask rather than tell when the author may know something I don't.
- Include a code suggestion when the fix is under five lines.
- No "nit:" prefixes, no emoji.

## Explanations
- Plain words first, code names only in the technical detail.

# Plan and publish

1. Establish the desired outcome, constraints and exclusions. Check the relevant source, callers, tests, docs and decisions on the current base. Record the revision. Search open and closed milestones, issues and PRs for reusable work. Preserve existing ownership.
2. Resolve product choices that affect scope, compatibility or acceptance. Ask only for decisions that evidence cannot settle. Mark affected work blocked while continuing independent planning.
3. Draft the [milestone](../assets/milestone-template.md) and one [issue](../assets/issue-template.md) per independently reviewable result. Use stable draft keys A, B, C. Fill prompts with facts, remove irrelevant prompts and use the repository's title conventions. Repeat essential constraints in each issue. Keep incidental implementation suggestions optional.
4. Draw the dependency graph. A hard edge means the consumer requires a specific result from its predecessor. Record that result. File overlap can require sequencing even without a hard edge. Group ready, disjoint changes into waves and respect repository concurrency limits.
5. Run [validation](validation.md) before publication. For planning only, deliver the draft and stop.

## Authorized publication

Use the confirmed repository explicitly. Reuse matching records. Never silently reassign an issue from another milestone. Create the milestone first and capture its returned number and URL. For example, with prepared Markdown files and a unique title per record:

```sh
gh api "repos/$repo/milestones" -f title="$title" -F description=@milestone.md --jq '[.number,.html_url]'
gh api "repos/$repo/issues" -f title="$issue_title" -F body=@issue.md -F milestone="$m" --jq '[.number,.html_url]'
```

Create issues in dependency order. Record each draft key, number and URL immediately. Replace keys in dependent bodies before posting. Resolve forward references and update the milestone table with actual issue links. Use a separate file per body. For example, after reconciling edits:

```sh
gh api -X PATCH "repos/$repo/milestones/$m" -F description=@milestone.md
gh issue edit "$n" -R "$repo" --body-file issue.md
```

On timeout or interruption, list existing records again and match by scope and links before retrying. Preserve human edits by comparing the latest body with the version read before writing. If intent conflicts, pause only the disputed update. Re-read and validate the published records.

## Changing an existing plan

Identify affected outcomes and consumers. Preserve rationale and completed history. Update the shared decision, affected issue bodies, dependencies and acceptance criteria together when authorized. Flag in-flight PRs that need reconsideration. Give new scope its own issue when authorized. Otherwise report the proposed follow-up. Never close or reopen records merely to make status match the plan.

# Working agreement (early stage)

How we run the `.pipeline` harness while the project is young and the human is
still learning the system. Keep it simple.

1. One task at a time, one branch at a time. No parallel feature branches or
   open PRs. Finish the current goal before starting the next.
2. Don't overload the backlog. A minor change to the current item or to the
   harness is done inside the current iteration; a new ITEM is created only
   when the change is genuinely separate work.
3. Step by step: feat -> PR -> merge -> back to main. One full cycle before the
   next. The human performs merges; Claude opens a PR and then waits on main.
4. Plan to the goals. Every PLAN starts by reading `config.plan.governing_docs`
   (the objectives + architecture MDs); the plan must cite which objective +
   architecture section it serves, and REVIEW re-checks it (`alignment`). Keeps
   the backlog goals-driven, not feature-drifting.

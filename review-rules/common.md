- Report only what a changed line actually gets wrong. Do not report something because a different design is possible
  (for example "only filters by one user", "could also support a date range") unless the change itself needs it.
- Do not report that the Angular app depends on an exact route, field name or status value when the matching Web API
  or database change in this feature provides exactly that value.
- A value the database writes as a literal (for example a status 'Pending') may be compared to the same literal in the
  Angular app; that is not a defect.

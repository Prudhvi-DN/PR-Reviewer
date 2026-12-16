- This is an SSDT project with explicit items: every new table, view, procedure or function file is added to
  `Datanitiv.OneView.Database.App.sqlproj` as `<Build Include="…"/>`, and every release script under `Releases\<version>\`
  as `<None Include="…"/>`.
- `DATETIME` (with `GETUTCDATE()` for *Utc columns) is the standard date-time type in this database. Do not suggest
  `DATETIME2` or `DATETIMEOFFSET`.
- A new NOT NULL column on an existing table has a DEFAULT or a backfill in a release script before it is enforced.
- A column is only dropped or narrowed once nothing reads it: check the EF Core entities in the Web API and the
  procedures, views and triggers that use it.
- Procedures start with `SET NOCOUNT ON`.

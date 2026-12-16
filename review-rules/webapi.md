- A connection taken from the DbContext (`_context.Database.GetDbConnection()`) is opened only when it is not open
  already (`var wasOpen = connection.State == ConnectionState.Open`) and closed again in a `finally` block only when the
  action opened it, as in `RosterActionsController`. Calling `OpenAsync()` on a connection EF has already opened throws.
- The acting user comes from the signed-in identity (`HttpContext.User.Identity.Name`), never from a user id in the
  request body or query string.
- Nullable reference types are off in this project: a missing query value binds to its default (0, false, null)
  instead of being rejected. A new query parameter is therefore optional for existing callers unless it has
  `[Required]` or `[BindRequired]`.
- Values written to a database column are validated in the API against that column's length, so oversized input is
  rejected with a 400 instead of a SQL error.

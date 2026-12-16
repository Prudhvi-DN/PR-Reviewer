- API calls use `this.appSettingService.webApiUrl` as the base URL, never a hard-coded host.
- Model interfaces declare only fields the Web API returns; a UI-only field is computed in the component, not declared
  on the API model.
- Subscriptions in components are ended when the component is destroyed (for example `takeUntil` or the `async` pipe).

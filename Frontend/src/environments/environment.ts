import packageInfo from '../../package.json';

// Dev: apiUrl/wsUrl stay empty so every request goes to http://localhost:4200 and proxy.conf.json
// forwards /api, /ws and /health to the backend. The browser then sees one origin, exactly like
// production behind nginx, so session cookies are first-party.
export const environment = {
  appVersion: packageInfo.version,
  production: false,
  apiUrl: '',
  wsUrl: ''
};
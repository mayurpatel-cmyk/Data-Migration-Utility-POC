import { environment } from 'src/environments/environment';

export function createApiWebSocketUrl(path: string): string {
  const baseUrl = environment.wsUrl || window.location.origin.replace(/^http/, 'ws');
  return `${baseUrl}${path}`;
}

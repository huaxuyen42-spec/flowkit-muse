export function endpointConfig(mode: string, env: Record<string, string>): {
  port: number; host?: string; strictPort?: boolean;
  proxy: { '/api': string; '/health': string; '/ws': { target: string; ws: boolean } };
};

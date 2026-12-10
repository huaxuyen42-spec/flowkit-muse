export function endpointConfig(mode, env) {
  const staging = mode === 'staging'
  const port = Number(env.FLOW_DASHBOARD_PORT || (staging ? NaN : 5173))
  const backend = env.FLOW_BACKEND_URL || (staging ? '' : 'http://127.0.0.1:8100')
  if (!Number.isInteger(port) || port < 1024 || port > 65535 ||
      !/^http:\/\/127\.0\.0\.1:[1-9][0-9]{0,4}$/.test(backend) ||
      Number(new URL(backend).port) > 65535 ||
      (staging && (port !== 15173 || backend !== 'http://127.0.0.1:18100'))) {
    throw new Error('Invalid or missing dashboard endpoint configuration')
  }
  return { port, ...(staging ? { host: '127.0.0.1', strictPort: true } : {}), proxy: {
    '/api': backend, '/ws': { target: backend.replace('http:', 'ws:'), ws: true }, '/health': backend,
  } }
}

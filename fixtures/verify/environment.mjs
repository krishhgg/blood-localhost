// What a child process may inherit. Everything else is left out, because a developer's shell can hold
// DATABASE_URL, REDIS_URL and similar names that point at real data.
const ALLOWED = [
  'PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'TERM', 'CI',
  'npm_config_cache', 'npm_config_registry', 'NODE_EXTRA_CA_CERTS',
  'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy',
]

export function childEnvironment(extra = {}) {
  const inherited = ALLOWED.filter((name) => process.env[name] !== undefined)
  return { ...Object.fromEntries(inherited.map((name) => [name, process.env[name]])), ...extra }
}

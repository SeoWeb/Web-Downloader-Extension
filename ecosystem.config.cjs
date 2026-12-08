// DEV-ONLY — never used in production (deploy-pipeline-hardening 0.6/D9).
// Production runs the frontend under the systemd unit
// scripts/prod/systemd/pagepocket-frontend.service (Restart=always, journald);
// pm2 (esp. its cluster mode) is banned in prod. This file stays only as a
// local-dev convenience — do not delete (other-agent context), do not deploy.
// Fork mode / exactly ONE instance: the BFF refresh single-flight is a
// process-local Map, so any second Next process serving the same pp_refresh
// cookie would trip the gateway's refresh-token reuse detection and revoke
// the user's tokens — production must run exactly one Next process or back
// the lock with Redis (pagepocket-frontend-auth, edge-and-share-fixes D5).
module.exports = {
  apps: [
    {
      name: "pagepocket-frontend",
      script: "npm",
      args: "run start -- -H 127.0.0.1",
      cwd: "./pagepocket/frontend",
      env: {
        NODE_ENV: "production",
        PORT: 3000,
        HOSTNAME: "127.0.0.1",
      },
      // Exactly one process — see the refresh single-flight note above (D5).
      instances: 1,
      exec_mode: "fork",
      autorestart: true,
      watch: false,
      max_memory_restart: "1G",
      log_date_format: "YYYY-MM-DD HH:mm:ss",
      error_file: "./pagepocket/frontend/logs/err.log",
      out_file: "./pagepocket/frontend/logs/out.log",
      merge_logs: true,
    },
  ],
};

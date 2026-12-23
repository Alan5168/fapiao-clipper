// Replaces railway.toml, which Railway stops reading on 2027-01-01.
// Merging does not change the live service; `railway config apply` does.
// Keep railway.toml until the first apply: the service's own builder is
// RAILPACK, and only railway.toml switches a deploy to Dockerfile.cloud.
//
// Preview (read-only), from a checkout linked to the project:
//   npm install --no-save --no-package-lock --ignore-scripts railway@3.26.0
//   railway config plan --verbose
import { defineRailway, project, service } from "railway/iac";

// This repository manages only its own service. Variables stay in Railway.
export const partial = "portal";

export default defineRailway(() => {
  const portal = service("portal", {
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile.cloud" },
    healthcheck: "/health",
    healthcheckTimeout: 60,
    deploy: { restartPolicyType: "ON_FAILURE" },
    replicas: { "iad": 1 },
    domains: ["i.laoli.site"],
  });

  return project("i-laoli-portal", {
    variables: { managed: false },
    resources: [portal],
  });
});

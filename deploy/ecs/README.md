# ECS Hosted Deployment

This directory contains the minimum AWS deployment assets needed to run the shared
`followupboss-mcp-hosted` entrypoint on ECS/Fargate.

The source-of-truth runtime contract still lives in:

- [`docs/hosted-deployment-guide.md`](../../docs/hosted-deployment-guide.md)
- [`docs/customer-onboarding-flow.md`](../../docs/customer-onboarding-flow.md)
- [`docs/security-incident-playbook.md`](../../docs/security-incident-playbook.md)
- [`docs/multi-tenant-hosting-checklist.md`](../../docs/multi-tenant-hosting-checklist.md)

## Files

- `task-definition.template.json`: ECS task definition template for the hosted server container.
- `task-role-policy.template.json`: least-privilege task-role policy template for hosted secret
  access, in Secrets Manager and in Parameter Store.

## Placeholder Values

Before registering the task definition, replace the placeholders below:

| Placeholder | Meaning |
| --- | --- |
| `__AWS_ACCOUNT_ID__` | AWS account ID that owns the ECR repository. |
| `__DEPLOYMENT_ENVIRONMENT__` | Hosted deployment environment label. The only supported shared deployment value is `production`. |
| `__FUB_OAUTH_CALLBACK_URL__` | Public callback URL registered on the Follow Up Boss OAuth app, such as `https://fub.theperry.group/oauth/follow-up-boss/callback`. |
| `__FUB_OAUTH_CLIENT_ID__` | Follow Up Boss OAuth client id. |
| `__FUB_OAUTH_CLIENT_SECRET_ARN__` | Secrets Manager ARN whose secret string is the Follow Up Boss OAuth client secret. |
| `__FUB_OAUTH_ENABLED__` | `true` to expose the hosted OAuth routes, otherwise `false`. The production workflow fills it from the `FUB_OAUTH_ENABLED` variable. |
| `__FUB_OAUTH_SYSTEM_KEY_SECRET_ARN__` | Secrets Manager ARN whose secret string is the registered-system key for OAuth-created tenant credentials. |
| `__FUB_OAUTH_SYSTEM_NAME__` | Registered Follow Up Boss system name associated with the OAuth app. |
| `__AWS_REGION__` | AWS region, such as `us-west-1`. |
| `__HOSTED_ISSUER_URL__` | Stable issuer URL for hosted auth, such as the customer portal or control plane. |
| `__HOSTED_RESOURCE_SERVER_URL__` | External HTTPS MCP URL, such as `https://fub.theperry.group/mcp`. |
| `__IMAGE_URI__` | Full ECR image URI, including tag. |
| `__LOG_GROUP_NAME__` | CloudWatch Logs group name for the ECS service. |
| `__REDIS_URL_SECRET_ARN__` | Secrets Manager ARN whose secret string is the complete Redis URL. |
| `__SENTRY_DSN__` | Sentry project DSN for hosted error monitoring. The production workflow requires a non-empty value; non-production or local renderings may leave it empty to disable Sentry. |
| `__SENTRY_ENVIRONMENT__` | Sentry environment name. The hosted MCP deployment uses `production`. |
| `__SENTRY_RELEASE__` | Sentry release identifier, usually package version plus Git SHA. |
| `__SENTRY_TRACES_SAMPLE_RATE__` | Optional Sentry trace sample rate between `0.0` and `1.0`; leave empty to disable tracing. |
| `__TASK_EXECUTION_ROLE_ARN__` | ECS task execution role ARN. |
| `__TASK_ROLE_ARN__` | ECS task role ARN used by the app at runtime. |
| `__TENANT_DATABASE_URL_SECRET_ARN__` | Secrets Manager ARN whose secret string is the complete PostgreSQL connection URL. |
| `__TENANT_PARAMETER_PREFIX_ARN__` | Parameter Store ARN prefix for the deployed MCP URL's tenant parameters: `arn:aws:ssm:REGION:ACCOUNT:parameter/` followed by the tenant secret prefix without a leading `/`, such as `arn:aws:ssm:us-east-1:123456789012:parameter/followupboss/prod/tenants/`. REGION is the `__TENANT_SECRET_REGION__` value and ACCOUNT is the AWS account that runs the ECS service. Used only by `task-role-policy.template.json`. |
| `__TENANT_SECRET_BACKEND__` | Where the server keeps each tenant's Follow Up Boss tokens: `secrets-manager` (the default) or `parameter-store`. The production workflow fills it from the `TENANT_SECRET_BACKEND` variable. |
| `__TENANT_SECRET_PREFIX__` | Tenant secret prefix for the deployed MCP URL. |
| `__TENANT_SECRET_PREFIX_ARN__` | Secrets Manager ARN prefix for the deployed MCP URL's tenant secrets. |
| `__TENANT_SECRET_REGION__` | AWS region for the tenant secret store. |

## Reference ECS Runtime Shape

Use one public Application Load Balancer plus one ECS/Fargate service in the default VPC or an
equivalent trusted VPC. The container should listen on port `8000`, and the ALB should forward
HTTPS traffic for `/mcp` to the task target group over HTTP.

The hosted `/mcp` path intentionally returns `401 invalid_token` to unauthenticated health probes.
That is a healthy hosted response, so the ALB target group matcher should accept `401`.

Recommended resources:

- 1 ECS cluster for the hosted MCP environment
- 1 ECS service for `followupboss-mcp-hosted`
- 1 task definition family named `followupboss-mcp-hosted`
- 1 CloudWatch log group
- 1 task execution role with `AmazonECSTaskExecutionRolePolicy`
- 1 task role with the inline policy derived from `task-role-policy.template.json`
- 1 ALB listener on `443`
- 1 Route53 alias record for the shared MCP hostname

## Reference Build And Push Commands

Create the ECR repository once:

```bash
aws ecr create-repository \
  --repository-name followupboss-mcp-hosted \
  --region __AWS_REGION__
```

Authenticate Docker against ECR:

```bash
aws ecr get-login-password --region __AWS_REGION__ | docker login \
  --username AWS \
  --password-stdin __AWS_ACCOUNT_ID__.dkr.ecr.__AWS_REGION__.amazonaws.com
```

Build and push the hosted image as a multi-architecture manifest so default ECS/Fargate runtimes
can pull it on either `linux/amd64` or `linux/arm64`:

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --tag __AWS_ACCOUNT_ID__.dkr.ecr.__AWS_REGION__.amazonaws.com/followupboss-mcp-hosted:production \
  --push .
```

## Secrets Layout

Store non-tenant runtime connection URLs separately from tenant credentials:

- one Secrets Manager secret whose secret string is the PostgreSQL connection URL used for
  `FOLLOWUPBOSS_TENANT_DATABASE_URL`
- one Secrets Manager secret whose secret string is the Redis URL used for
  `FOLLOWUPBOSS_REDIS_URL`
- one Secrets Manager secret whose secret string is the Follow Up Boss OAuth client secret
- one Secrets Manager secret whose secret string is the Follow Up Boss registered-system key used
  for OAuth-created tenant credentials
- one Secrets Manager prefix for tenant Follow Up Boss credentials scoped to the deployed MCP URL;
  with `FOLLOWUPBOSS_TENANT_SECRET_BACKEND=parameter-store`, the same path in Parameter Store holds
  them as SecureString parameters (see
  [Moving Tenant Credentials To Parameter Store](#moving-tenant-credentials-to-parameter-store))

Do not place raw tenant Follow Up Boss API keys, OAuth access tokens, or `system_key` values in
the ECS task definition or any plaintext database column.

## Registering The Task Definition

After replacing all placeholders in `task-definition.template.json`, register it with:

```bash
aws ecs register-task-definition \
  --cli-input-json file://deploy/ecs/task-definition.rendered.json \
  --region us-west-1
```

After replacing placeholders in `task-role-policy.template.json`, attach it to the ECS task role:

```bash
aws iam put-role-policy \
  --role-name followupboss-mcp-hosted-task-role \
  --policy-name FollowUpBossHostedTaskSecrets \
  --policy-document file://deploy/ecs/task-role-policy.rendered.json
```

The policy's Parameter Store statement goes unused while the server keeps the default
`secrets-manager` backend. It has to be in place before the backend changes.

## Post-Deploy Validation

Use the production validation commands in [`docs/hosted-deployment-guide.md`](../../docs/hosted-deployment-guide.md)
once the shared production MCP URL is live. Do not widen rollout until
[`docs/multi-tenant-hosting-checklist.md`](../../docs/multi-tenant-hosting-checklist.md) Phase 9
is completed with real evidence.

## GitHub Actions Production Deploy

The repository now includes `.github/workflows/deploy-production.yml` for automated production deploys.
It triggers on pushes to `main` and on manual dispatch, reruns `make release-validate`, builds and
pushes the hosted image to ECR, renders `deploy/ecs/task-definition.template.json`, registers a new
task definition revision, updates the ECS service, and waits for the service to become stable.

Configure a GitHub Actions environment named `production` with these repository or environment
variables:

- `AWS_REGION`
- `DEPLOYMENT_ENVIRONMENT` (optional; defaults to `production` in the workflow)
- `ECR_REPOSITORY`
- `ECS_CLUSTER`
- `ECS_SERVICE`
- `HOSTED_ISSUER_URL`
- `HOSTED_RESOURCE_SERVER_URL`
- `LOG_GROUP_NAME`
- `SENTRY_DSN` (required; the production workflow rejects an empty value)
- `SENTRY_ENVIRONMENT` (optional; defaults to lowercase `production` in the production workflow and must be lowercase `production` when set)
- `SENTRY_TRACES_SAMPLE_RATE` (optional; leave empty to disable tracing)
- `TENANT_SECRET_PREFIX`
- `TENANT_SECRET_REGION`
- `TENANT_SECRET_BACKEND` (optional; `secrets-manager` or `parameter-store`. The workflow uses
  `secrets-manager` when it is unset or empty, and its configuration check stops the run before
  any change when it holds any other text)

The current production Sentry project is `theperrygroup/followupboss-mcp` in the US Sentry region.
Keep the project DSN in the GitHub `production` environment's `SENTRY_DSN` variable instead of
hardcoding it in this template.

The production workflow sets `SENTRY_RELEASE` to `followupboss-mcp@${{ github.sha }}` when rendering
the task definition. Its sanitized deployment receipt includes the exact registered task-definition
ARN. After authenticated modern and legacy live probes, use the workflow's `record-acceptance`
operation to bind separate sanitized-evidence digests to that ARN and Git SHA in an immutable
Actions artifact. Finalization accepts the successful callback run ID, not operator-supplied release
identifiers.

Restrict the `production` environment's deployment branch policy to `main`. The workflow also
rejects every other ref before a job can receive environment secrets. The OIDC deployment role must
allow the existing ECR image upload, task-definition registration, and service update actions plus
the metadata probe and migration runner's `ecs:DescribeServices`, `ecs:DescribeTaskDefinition`, `ecs:RunTask`,
`ecs:DescribeTasks`, and `logs:GetLogEvents` actions. Its `iam:PassRole` scope must
include the configured task and task execution roles used by the metadata probe and dedicated
migration task. Both one-shot definitions use the dedicated
`followupboss-mcp-oauth-resource-migration` task family so the role can keep one narrow
`ecs:RunTask` resource boundary. The metadata probe runs the current production image under the
existing task role,
requires the running task definition's image to be content-addressed by digest, requests only
`secretsmanager:DescribeSecret`, injects no secret values, and emits an allowlisted version-metadata
receipt. The workflow safely converts a proven bare reference once, then keeps the sole completed
ECS deployment, migration task, and new release on that authoritative immutable database-secret
version. Only explicit `expand` may perform the first pin and enable the deployment circuit breaker;
all other migration operations fail closed while the service remains bare and never update it. The
workflow conservatively proves that the current deployment postdates the secret version, rejects a
distinct `AWSPENDING` version, and requires unchanged version metadata after the first pin. It never
auto-advances an already-pinned service during secret rotation.

Set `FUB_OAUTH_ENABLED=true` only after configuring the hosted OAuth app. When OAuth is enabled,
also configure these variables:

- `FUB_OAUTH_CALLBACK_URL`
- `FUB_OAUTH_CLIENT_ID`
- `FUB_OAUTH_SYSTEM_NAME`

Configure the same `production` environment with these secrets:

- `AWS_ROLE_TO_ASSUME`
- `REDIS_URL_SECRET_ARN`
- `TENANT_DATABASE_URL_SECRET_ARN` (the canonical bare Secrets Manager ARN; do not append a version)
- `TASK_EXECUTION_ROLE_ARN`
- `TASK_ROLE_ARN`

When `FUB_OAUTH_ENABLED=true`, also configure these secrets:

- `FUB_OAUTH_CLIENT_SECRET_ARN`
- `FUB_OAUTH_SYSTEM_KEY_SECRET_ARN`

The repository also includes `.github/workflows/publish.yml` for PyPI releases. That workflow
triggers on `v*` tags, reruns `make release-validate`, verifies the tag matches
`pyproject.toml`'s package version, and publishes the package only after those checks pass.

## Moving Tenant Credentials To Parameter Store

By default the hosted server keeps each connected user's Follow Up Boss tokens in one Secrets
Manager secret per credential. `FOLLOWUPBOSS_TENANT_SECRET_BACKEND=parameter-store`, which the
production workflow sets from its `TENANT_SECRET_BACKEND` variable, keeps them in Parameter Store
SecureString parameters instead, encrypted with the AWS managed `aws/ssm` key, so the role policy
needs no KMS statement. Credential rows keep their `secret_ref`. A parameter is named `/` plus the
secret name: the secret `followupboss/prod/tenants/<credential_id>`, or its full ARN, becomes the
parameter `/followupboss/prod/tenants/<credential_id>`.

With `parameter-store` the server reads the parameter, and reads the old secret only when Parameter
Store answers that the parameter does not exist. Every other Parameter Store error fails closed.
Each token write goes to the parameter first and then also to the old secret when one exists, so the
old secrets stay current. In this mode the server never creates a secret.

The server reads a parameter as often as it reads a secret today, and a throttled Parameter Store
read fails closed. Parameter Store's default read throughput is far lower than that of Secrets
Manager, so before step 3 compare the server's present rate of `GetSecretValue` calls with the
Parameter Store throughput quota of the account and region, and turn on Parameter Store's higher
throughput setting when the rate comes near that quota.

Check the secret names before step 3. The server turns each credential's secret reference into a
parameter name: a plain name `P` becomes `/P`, and an ARN becomes `/` plus the secret name in it,
without the hyphen and six letters or digits that AWS adds to the end of every full ARN. Two kinds
of names do not survive this:

- A name that holds `+`, `=`, or `@`. Secrets Manager allows these characters, Parameter Store does
  not. The server cannot read such a parameter, and from the switch on it does not fall back to the
  old secret for it, so that credential stops working.
- A name that ends in a hyphen and six letters or digits, when the credential refers to it by a
  partial ARN (an ARN without the six characters that AWS adds). The server then cuts the end of the
  name and reads another parameter, which can belong to another credential. AWS advises against
  such names for the same reason.

Before step 3, give each credential with such a name a new secret whose name is safe, or let it
refer to its secret by the plain name or the complete ARN. The names that the server makes itself
for connected users are always safe, as long as the prefix itself holds only letters, digits, `_`,
`.`, `-`, and `/`.

Move in this order:

1. Role policy: render `task-role-policy.template.json`, `__TENANT_PARAMETER_PREFIX_ARN__` included,
   and put it on the task role with the `aws iam put-role-policy` command above.
2. Release: deploy this release with `TENANT_SECRET_BACKEND` still unset (or `secrets-manager`). A
   push to `main` does that. The server behaves exactly as before; its task definition only gains
   `FOLLOWUPBOSS_TENANT_SECRET_BACKEND=secrets-manager`.
3. Setting: set `TENANT_SECRET_BACKEND` to `parameter-store` in the `production` environment and
   run the workflow's `deploy` operation. The switch has happened only when that run has finished
   successfully: its `Verify the deployed ECS release` step found the service stable on the new
   task definition alone. Until then, tasks of the old task definition still serve users and write
   refreshed tokens to the old secret alone. After the switch every token write goes to the
   parameter, and also to the user's old secret when there is one.
4. Copy script: from a checkout of `main`, with operator credentials that allow
   `secretsmanager:ListSecrets`, `secretsmanager:GetSecretValue`, `ssm:GetParameter`, and
   `ssm:PutParameter`, run the copy script once without `--apply`, which changes nothing and prints
   the counts, then with `--apply`. Use the deployment's `TENANT_SECRET_REGION` and
   `TENANT_SECRET_PREFIX` values:

   ```bash
   uv run python scripts/copy_tenant_secrets_to_parameter_store.py --region us-east-1 --prefix followupboss/prod/tenants/
   uv run python scripts/copy_tenant_secrets_to_parameter_store.py --region us-east-1 --prefix followupboss/prod/tenants/ --apply
   ```

   The script copies only the secrets that have no parameter yet and never overwrites a parameter:
   one that is already there was written by the server and is newer. `--limit N` caps the writes of
   one run. It prints counts only, never a name or a token, and its last line is `RESULT: OK`
   (exit code 0) once every secret has a parameter, or `RESULT: NOT DONE (<n> without a parameter)`
   (exit code 1): then run it again. A `different` count is normal after a token refresh while the
   server runs on `parameter-store`. The script is not a repair tool and never overwrites.

   Start it only after the switch, once the run of step 3 has finished successfully: never while
   that run is still going, and never after a failed or rolled-back run. No tenant parameter may
   exist before the switch: the server reads a parameter that exists as it is and never falls back
   to the secret for it, while tasks of the old task definition, which serve users until the
   switch, write refreshed tokens to the old secret alone. The only exceptions are the parameters
   that tasks of the new task definition write themselves during the run of step 3. When the run
   of step 3 fails, the switch has not happened, but the failed run may already have put tasks of
   the new task definition into service, and they write parameters: fix the cause and run step 3
   again. If the service rolled back to the old task definition, tasks of the new one may already
   have written parameters that now fall behind, so before you run step 3 again, delete every
   tenant parameter under the prefix, as for a second switch below. If you go back after a failed
   run instead of running step 3 again, treat the next move as a second switch as well: delete
   every tenant parameter first.
5. Old secrets: after two weeks without a problem, delete the old tenant secrets. Delete them only
   when a new run of the copy script without `--apply` ends with `RESULT: OK`, which shows that
   every secret has its parameter.

Going back is the setting alone: set `TENANT_SECRET_BACKEND` to `secrets-manager`, or delete the
variable, and run the `deploy` operation. As with step 3, the server has gone back only when that
run has finished successfully. Users who connected before step 3 keep their login both ways,
because the server kept their old secret current. Users who first connected after step 3 have no
Secrets Manager secret, so after going back they must connect again. After step 5 the old secrets
are gone, and the setting alone no longer goes back.

After going back the server writes only the old secrets, so the parameters fall behind. To switch to
`parameter-store` a second time, once the server has gone back, first delete every tenant parameter
under the prefix, then take step 3 again, then run the copy script again as in step 4.

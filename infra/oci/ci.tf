# Dedicated least-privilege identity for CI (GitHub Actions). CD runs commands on the VM
# through the Oracle Cloud Agent "Run Command" plugin via the OCI API (no SSH, port 22 not
# needed by CI). The policy therefore grants ONLY:
#   * instance-agent-command-family  (create a command + read its executions/output)
#   * read instances                 (resolve the target instance)
#   * read instance-agent-plugins    (check the Run Command plugin is RUNNING)
# No security-list, network, storage or identity rights.
# Skipped entirely while var.ci_api_public_key is empty.
locals {
  ci_enabled = var.ci_api_public_key != ""
}

resource "oci_identity_user" "ci" {
  count          = local.ci_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  name           = "learnguard-ci"
  email          = var.ci_user_email
  description    = "LearnGuard CI/CD - may only run commands on the VM via Run Command"
  freeform_tags  = local.tags
}

resource "oci_identity_group" "ci" {
  count          = local.ci_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  name           = "learnguard-ci-group"
  description    = "LearnGuard CI/CD least-privilege group (Run Command only)"
  freeform_tags  = local.tags
}

resource "oci_identity_user_group_membership" "ci" {
  count    = local.ci_enabled ? 1 : 0
  user_id  = oci_identity_user.ci[0].id
  group_id = oci_identity_group.ci[0].id
}

# Statements reference the group by OCID so they work regardless of identity-domain naming.
# VERIFY NOTE: `manage instance-agent-command-family` is the documented grant for creating
# commands (the family = instance-agent-commands + instance-agent-command-executions; CREATE
# needs the manage level). See Oracle's Run Command IAM policy documentation.
resource "oci_identity_policy" "ci" {
  count          = local.ci_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  name           = "learnguard-ci-policy"
  description    = "CI: Run Command on instances + read instances/agent plugins. Nothing else."
  freeform_tags  = local.tags
  statements = [
    "Allow group id ${oci_identity_group.ci[0].id} to manage instance-agent-command-family in tenancy",
    "Allow group id ${oci_identity_group.ci[0].id} to read instance-agent-command-execution-family in tenancy",
    "Allow group id ${oci_identity_group.ci[0].id} to read instances in tenancy",
    "Allow group id ${oci_identity_group.ci[0].id} to read instance-agent-plugins in tenancy",
  ]
}

resource "oci_identity_api_key" "ci" {
  count     = local.ci_enabled ? 1 : 0
  user_id   = oci_identity_user.ci[0].id
  key_value = var.ci_api_public_key
}

# The agent itself also needs permission to poll and report executions. Scope the
# dynamic group to this instance; after resume its matching rule follows the new OCID.
resource "oci_identity_dynamic_group" "run_command_vm" {
  count          = local.ci_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  name           = "learnguard-run-command-vm"
  description    = "Allow only the LearnGuard VM to process its own Run Command executions"
  # The instance OCID rule is the one verified to work with Run Command (the tag-only rule left
  # the agent's poll at 404 NotAuthorizedOrNotFound). Keep the tag rule as a fallback so a
  # pause -> resume (new OCID) still matches once the OCID rule is stale.
  matching_rule = var.run_command_instance_id != "" ? "ANY {instance.id = '${var.run_command_instance_id}', ALL {instance.compartment.id = '${var.tenancy_ocid}', tag.project.value = 'learnguard'}}" : "ALL {instance.compartment.id = '${var.tenancy_ocid}', tag.project.value = 'learnguard'}"
  freeform_tags = local.tags
}

resource "oci_identity_policy" "run_command_vm" {
  count          = local.ci_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  name           = "learnguard-run-command-vm-policy"
  description    = "Allow the VM agent to process only its own command executions"
  statements = [
    "Allow dynamic-group id ${oci_identity_dynamic_group.run_command_vm[0].id} to use instance-agent-command-execution-family in tenancy where request.instance.id=target.instance.id",
  ]
}

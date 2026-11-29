# Hard cost guard: zero quota on PAID compute (and, optionally, NAT / load balancer / database)
# families. NOT touched on purpose: Always Free A1 (standard-a1-core-count /
# standard-a1-memory-count), block-volume, object-storage, budgets and identity.
#
# Gated because:
#   * quotas need a Pay-As-You-Go tenancy (not available on trial / Always-Free-only), and
#   * an unknown quota name makes the whole `oci_limits_quota` apply fail.
#
# Two tiers:
#   enable_quotas           -> compute-core x86 shape families (names: believed correct).
#   enable_quotas_extended  -> NAT / load-balancer / database statements (names UNVERIFIED).
#
# Verify names before enabling (read-only, run by the operator):
#   oci limits definition list --service-name compute        --all --query 'data[].name'
#   oci limits definition list --service-name vcn            --all --query 'data[].name'
#   oci limits definition list --service-name load-balancer  --all --query 'data[].name'
# A rejected line can simply be deleted - nothing else depends on it. Extra statements can also
# be added without editing this file via var.extra_quota_statements.
locals {
  # Family `compute-core` (flex x86 shapes). CONFIDENCE: medium-high.
  quota_compute_statements = [
    "set compute-core quota standard-e4-core-count to 0 in tenancy",
    "set compute-core quota standard-e5-core-count to 0 in tenancy",
    "set compute-core quota standard3-core-count to 0 in tenancy",
  ]

  # CONFIDENCE: LOW-MEDIUM - names differ between tenancies/regions; verify with the commands above.
  quota_extended_statements = [
    "set vcn quota nat-gateway-count to 0 in tenancy",           # paid NAT gateway - UNVERIFIED
    "set load-balancer quota lb-flexible-count to 0 in tenancy", # UNVERIFIED (incl. the free 10 Mbps LB; we use none)
    "zero database quotas in tenancy",                           # Oracle documents the database quota family.
  ]
}

resource "oci_limits_quota" "cost_guard" {
  count          = var.enable_quotas ? 1 : 0
  compartment_id = var.tenancy_ocid # quotas live in the tenancy (root) compartment
  name           = "${local.name}-zero-cost-guard"
  description    = "Block paid compute families; Always Free A1 stays allowed."
  freeform_tags  = local.tags

  statements = concat(
    local.quota_compute_statements,
    var.enable_quotas_extended ? local.quota_extended_statements : [],
    var.extra_quota_statements,
  )
}

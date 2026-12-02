variable "region" {
  type    = string
  default = "ap-singapore-1"
}

variable "oci_profile" {
  description = "Profile in ~/.oci/config (ignored in CI where OCI_* env vars are used)."
  type        = string
  default     = "DEFAULT"
}

variable "tenancy_ocid" {
  description = "Tenancy OCID. Resources are created in the root compartment (free, simplest)."
  type        = string
}

variable "environment" {
  type    = string
  default = "prod"
}

variable "run_command_instance_id" {
  description = "OCID of the VM to pin in the Run Command dynamic group (verified-working rule). Empty = tag-based rule only."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Always-Free guardrails: Terraform REFUSES anything that could cost money.
# Always Free A1 pool = 4 OCPU / 24 GB total, block storage = 200 GB total.
# (The trial quota shown by `oci limits` is 41 cores: do NOT exceed 4.)
# ---------------------------------------------------------------------------
variable "vm_enabled" {
  description = "false = destroy only the VM (pause). VCN, reserved IP and data volume are kept."
  type        = bool
  default     = true
}

variable "vm_shape" {
  type    = string
  default = "VM.Standard.A1.Flex"
  validation {
    condition     = var.vm_shape == "VM.Standard.A1.Flex"
    error_message = "Only the Always-Free shape VM.Standard.A1.Flex is allowed."
  }
}

variable "vm_ocpus" {
  type    = number
  default = 4
  validation {
    condition     = var.vm_ocpus >= 1 && var.vm_ocpus <= 4
    error_message = "Always Free allows at most 4 A1 OCPUs."
  }
}

variable "vm_memory_gb" {
  type    = number
  default = 24
  validation {
    condition     = var.vm_memory_gb >= 6 && var.vm_memory_gb <= 24
    error_message = "Always Free allows at most 24 GB of A1 memory."
  }
}

variable "boot_volume_gb" {
  type    = number
  default = 50
}

variable "data_volume_gb" {
  type    = number
  default = 100
  validation {
    condition     = var.data_volume_gb >= 50 && var.data_volume_gb <= 150
    error_message = "data_volume_gb must be 50..150."
  }
}

variable "operator_ssh_public_key" {
  type = string
  validation {
    condition     = startswith(var.operator_ssh_public_key, "ssh-ed25519 ") || startswith(var.operator_ssh_public_key, "ssh-rsa ")
    error_message = "operator_ssh_public_key must be an ssh-ed25519/ssh-rsa public key."
  }
}

variable "enable_ssh_ingress" {
  description = <<-EOT
    Operator break-glass SSH. true (default, keeps the current VM reachable) = port 22 open to
    allowed_ssh_cidrs. false = direct operator port-22 ingress rules are removed; the
    subnet rule for Bastion remains. CI never needs SSH.
  EOT
  type        = bool
  default     = true
}

variable "bastion_client_cidrs" {
  description = "Client CIDRs permitted to connect to Bastion; IAM and session SSH keys control access."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "allowed_ssh_cidrs" {
  description = "Operator break-glass CIDRs for port 22 (only used when enable_ssh_ingress = true). CI never uses SSH."
  type        = list(string)
  default     = []
  validation {
    condition     = !contains(var.allowed_ssh_cidrs, "0.0.0.0/0")
    error_message = "allowed_ssh_cidrs must not contain 0.0.0.0/0."
  }
}

check "ssh_ingress_has_cidrs" {
  assert {
    condition     = !var.enable_ssh_ingress || length(var.allowed_ssh_cidrs) > 0
    error_message = "enable_ssh_ingress = true but allowed_ssh_cidrs is empty: no port-22 rule would be created."
  }
}

variable "allowed_web_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "budget_alert_email" {
  description = "If set, creates a 1 USD/month budget with an alert at 1% actual spend."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# CI identity (Run Command, no SSH), cost-guard quotas
# ---------------------------------------------------------------------------
variable "ci_api_public_key" {
  description = "PEM public key (RSA 2048+) of the CI API key pair. Empty = the CI identity (user/group/policy/key) is NOT created."
  type        = string
  default     = ""
}

variable "enable_quotas" {
  description = "Create hard-zero quotas for paid compute/NAT/LB/database families (A1, block volume, object storage, budgets, identity stay allowed). Works ONLY on Pay-As-You-Go tenancies; a wrong quota name aborts apply, hence default false."
  type        = bool
  default     = false
}

variable "enable_quotas_extended" {
  description = "Also zero NAT gateway / load balancer / database quotas (names UNVERIFIED - see quotas.tf). Only effective when enable_quotas = true."
  type        = bool
  default     = false
}

variable "extra_quota_statements" {
  description = "Additional quota statements appended when enable_quotas = true (e.g. load balancer / database families, verified by the operator)."
  type        = list(string)
  default     = []
}

# Boot + data must stay inside the 200 GB Always Free block storage pool.
check "always_free_storage" {
  assert {
    condition     = var.boot_volume_gb + var.data_volume_gb <= 190
    error_message = "boot_volume_gb + data_volume_gb must be <= 190 GB (Always Free limit 200 GB)."
  }
}

variable "ci_user_email" {
  description = "Primary email required by OCI Identity Domains for the CI user (must be unique in the domain; a Gmail +alias works)."
  type        = string
  default     = ""
  validation {
    condition     = var.ci_api_public_key == "" || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.ci_user_email))
    error_message = "ci_user_email must be a valid email when the CI identity is enabled."
  }
}

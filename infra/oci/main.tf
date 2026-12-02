locals {
  name               = "learnguard-${var.environment}"
  tags               = { project = "learnguard", env = var.environment, managed-by = "terraform" }
  public_subnet_cidr = "10.0.1.0/24"
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

# Latest Canonical Ubuntu 24.04 aarch64 image compatible with A1.
data "oci_core_images" "ubuntu_arm" {
  compartment_id           = var.tenancy_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = var.vm_shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

# ---------------- Network (all free) ----------------
resource "oci_core_vcn" "vcn" {
  compartment_id = var.tenancy_ocid
  display_name   = "${local.name}-vcn"
  cidr_blocks    = ["10.0.0.0/16"]
  dns_label      = "lg"
  freeform_tags  = local.tags
}

resource "oci_core_internet_gateway" "igw" {
  compartment_id = var.tenancy_ocid
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${local.name}-igw"
}

resource "oci_core_route_table" "rt" {
  compartment_id = var.tenancy_ocid
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${local.name}-rt"
  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.igw.id
  }
}

resource "oci_core_security_list" "sl" {
  compartment_id = var.tenancy_ocid
  vcn_id         = oci_core_vcn.vcn.id
  display_name   = "${local.name}-sl"

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  ingress_security_rules {
    source   = local.public_subnet_cidr
    protocol = "6"
    tcp_options {
      min = 22
      max = 22
    }
  }

  dynamic "ingress_security_rules" {
    for_each = var.enable_ssh_ingress ? var.allowed_ssh_cidrs : []
    content {
      source   = ingress_security_rules.value
      protocol = "6"
      tcp_options {
        min = 22
        max = 22
      }
    }
  }

  dynamic "ingress_security_rules" {
    for_each = setproduct(var.allowed_web_cidrs, [80, 443])
    content {
      source   = ingress_security_rules.value[0]
      protocol = "6"
      tcp_options {
        min = ingress_security_rules.value[1]
        max = ingress_security_rules.value[1]
      }
    }
  }

  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "1" # ICMP (path MTU discovery)
    icmp_options {
      type = 3
      code = 4
    }
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = var.tenancy_ocid
  vcn_id                     = oci_core_vcn.vcn.id
  display_name               = "${local.name}-public"
  cidr_block                 = local.public_subnet_cidr
  route_table_id             = oci_core_route_table.rt.id
  security_list_ids          = [oci_core_security_list.sl.id]
  dns_label                  = "pub"
  prohibit_public_ip_on_vnic = false
}

resource "oci_bastion_bastion" "bastion" {
  bastion_type                 = "STANDARD"
  compartment_id               = var.tenancy_ocid
  name                         = "learnguard-bastion"
  target_subnet_id             = oci_core_subnet.public.id
  client_cidr_block_allow_list = var.bastion_client_cidrs
  max_session_ttl_in_seconds   = 10800
  freeform_tags                = local.tags
}

# ---------------- Persistent data volume (kept on pause) ----------------
resource "oci_core_volume" "data" {
  compartment_id      = var.tenancy_ocid
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[0].name
  display_name        = "${local.name}-data"
  size_in_gbs         = var.data_volume_gb
  vpus_per_gb         = 10 # Balanced; within Always Free
  freeform_tags       = local.tags

  lifecycle {
    prevent_destroy = false # `destroy` workflow requires explicit DESTROY confirmation
  }
}

# ---------------- VM (Always Free Ampere A1) ----------------
resource "oci_core_instance" "vm" {
  count               = var.vm_enabled ? 1 : 0
  compartment_id      = var.tenancy_ocid
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[0].name
  display_name        = "${local.name}-vm"
  shape               = var.vm_shape
  freeform_tags       = local.tags

  shape_config {
    ocpus         = var.vm_ocpus
    memory_in_gbs = var.vm_memory_gb
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu_arm.images[0].id
    boot_volume_size_in_gbs = var.boot_volume_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = false # reserved IP attached below (stable across pause/resume)
    hostname_label   = "lg"
  }

  metadata = {
    ssh_authorized_keys = var.operator_ssh_public_key
    user_data = base64encode(templatefile("${path.module}/cloud-init.yaml", {
      operator_ssh_public_key = var.operator_ssh_public_key
      environment             = var.environment
    }))
  }

  # Keep the Run Command plugin enabled: CD executes everything through it (no SSH).
  agent_config {
    is_management_disabled = false
    is_monitoring_disabled = false
    plugins_config {
      name          = "Compute Instance Run Command"
      desired_state = "ENABLED"
    }
    plugins_config {
      name          = "Bastion"
      desired_state = "ENABLED"
    }
  }

  preserve_boot_volume = false

  lifecycle {
    ignore_changes = [metadata, source_details[0].source_id]
  }
}

resource "oci_core_volume_attachment" "data" {
  count           = var.vm_enabled ? 1 : 0
  attachment_type = "paravirtualized"
  instance_id     = oci_core_instance.vm[0].id
  volume_id       = oci_core_volume.data.id
  device          = "/dev/oracleoci/oraclevdb"
}

data "oci_core_vnic_attachments" "vm" {
  count          = var.vm_enabled ? 1 : 0
  compartment_id = var.tenancy_ocid
  instance_id    = oci_core_instance.vm[0].id
}

data "oci_core_private_ips" "vm" {
  count   = var.vm_enabled ? 1 : 0
  vnic_id = data.oci_core_vnic_attachments.vm[0].vnic_attachments[0].vnic_id
}

# Reserved public IP: free, survives pause/resume, so the sslip.io hostname and
# the Let's Encrypt cert stay valid.
resource "oci_core_public_ip" "reserved" {
  compartment_id = var.tenancy_ocid
  lifetime       = "RESERVED"
  display_name   = "${local.name}-ip"
  private_ip_id  = var.vm_enabled ? data.oci_core_private_ips.vm[0].private_ips[0].id : null
  freeform_tags  = local.tags
}

# ---------------- Safety net: 1 USD budget alert ----------------
resource "oci_budget_budget" "guard" {
  count          = var.budget_alert_email == "" ? 0 : 1
  compartment_id = var.tenancy_ocid
  target_type    = "COMPARTMENT"
  targets        = [var.tenancy_ocid]
  amount         = 1
  reset_period   = "MONTHLY"
  display_name   = "${local.name}-zero-cost-guard"
}

resource "oci_budget_alert_rule" "guard" {
  count          = var.budget_alert_email == "" ? 0 : 1
  budget_id      = oci_budget_budget.guard[0].id
  type           = "ACTUAL"
  threshold      = 1
  threshold_type = "PERCENTAGE"
  recipients     = var.budget_alert_email
  display_name   = "any-spend-alert"
  message        = "LearnGuard OCI spend detected - expected 0 USD (Always Free)."
}

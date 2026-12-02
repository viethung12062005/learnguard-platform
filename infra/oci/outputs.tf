output "public_ip" {
  description = "Reserved public IPv4"
  value       = oci_core_public_ip.reserved.ip_address
}

output "sslip_hostname" {
  description = "Free hostname (no domain needed) - used for Let's Encrypt"
  value       = "${replace(oci_core_public_ip.reserved.ip_address, ".", "-")}.sslip.io"
}

output "url" {
  value = "https://${replace(oci_core_public_ip.reserved.ip_address, ".", "-")}.sslip.io"
}

output "instance_id" {
  description = "VM OCID -> GitHub Environment var OCI_INSTANCE_ID (null while paused)"
  value       = try(oci_core_instance.vm[0].id, null)
}

output "bastion_id" {
  description = "OCI Bastion OCID for operator sessions"
  value       = oci_bastion_bastion.bastion.id
}

output "security_list_id" {
  description = "Security list OCID (informational; CI no longer edits it)"
  value       = oci_core_security_list.sl.id
}

output "ci_user_ocid" {
  description = "CI user OCID -> GitHub Environment secret OCI_CI_USER_OCID (null while ci_api_public_key is empty)"
  value       = try(oci_identity_user.ci[0].id, null)
}

output "ci_api_key_fingerprint" {
  description = "Fingerprint of the CI API key -> GitHub Environment secret OCI_CI_FINGERPRINT"
  value       = try(oci_identity_api_key.ci[0].fingerprint, null)
}

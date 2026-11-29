terraform {
  required_version = ">= 1.6.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 6.0"
    }
  }
}

provider "oci" {
  # Auth: ~/.oci/config profile locally; OCI_* env vars (API key) in CI.
  region              = var.region
  config_file_profile = var.oci_profile
}

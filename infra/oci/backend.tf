# Remote state in OCI Object Storage (Always Free: 20 GB) via its S3-compatible API.
# Partial config: bucket + endpoint are injected at init (scripts/oci/tf.sh and CI).
terraform {
  backend "s3" {
    key                         = "learnguard/oci/terraform.tfstate"
    region                      = "ap-singapore-1"
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    skip_s3_checksum            = true
    use_path_style              = true
  }
}

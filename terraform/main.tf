terraform {
  backend "gcs" {
    bucket = "sac-prod-tf--changelog-x"
  }

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.7"
    }
  }
}

provider "google" {
  project = local.project
  region  = local.region
  zone    = local.zone
}

locals {
  project         = "changelog-twitter-poster"
  project_id      = "changelog-twitter-poster"
  project_num     = "157958522731"
  region          = "us-west1"
  zone            = "us-west1-b"
  bucket_location = "US-WEST1"
}

resource "google_storage_bucket" "staging_bucket" {
  name          = "${local.project}-cloud-function-staging"
  location      = "US"
  force_destroy = false

  public_access_prevention    = "enforced"
  uniform_bucket_level_access = false

  versioning {
    enabled = true
  }
}

# Holds posted-guids.json, the changelog entries the function has already
# posted. Versioned so a bad write can be rolled back. The deployer cannot
# create buckets, so a human applies this once.
resource "google_storage_bucket" "state_bucket" {
  name          = "${local.project}-state"
  location      = local.bucket_location
  force_destroy = false

  public_access_prevention    = "enforced"
  uniform_bucket_level_access = true

  versioning {
    enabled = true
  }
}

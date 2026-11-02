provider "aws" {
    region = var.region
    profile = "gp"

    default_tags {
        tags = {
            project = car.project_name
            ManagedBy = "terraform"
            Environment = "test"
        }
    }
}
locals {
  config = yamldecode(file("${path.module}/config.yaml"))
}

module "compute" {
  source    = "../../modules/compute"
  instances = local.config.instances
}

resource "aws_subnet" "web" {
  cidr_block = "192.0.2.0/24"
}

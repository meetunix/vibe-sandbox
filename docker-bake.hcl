group "default" {
  targets = ["build", "push"]
}

variable "VIBE_VERSION" {
  default = "unknown"
}

# `base` builds for the builder's native platform (local builds);
# `push-base` pins linux/amd64 for publishing, matching the `push` target.
target "base" {
  dockerfile = "Dockerfile.base"
  tags = ["nachtsieb/vibe-sandbox-base:latest"]
}

target "build" {
  dockerfile = "Dockerfile"
  tags = ["nachtsieb/vibe-sandbox:latest"]
  args = {
    CACHE_BUSTER = "${VIBE_VERSION}"
  }
}

target "push" {
  inherits = ["build"]
  platforms = ["linux/amd64"]
}

target "push-base" {
  inherits = ["base"]
  platforms = ["linux/amd64"]
}
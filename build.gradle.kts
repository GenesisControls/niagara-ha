/*
 * Copyright 2026 GenesisControls. All Rights Reserved.
 */

plugins {
  id("com.tridium.niagara")
  id("com.tridium.vendor")
  id("com.tridium.niagara-signing")
  id("com.tridium.convention.niagara-home-repositories")
}

vendor {
  defaultVendor("GenesisControls")
  defaultModuleVersion("1.0")
}

subprojects {
  repositories {
    mavenCentral()
  }
}

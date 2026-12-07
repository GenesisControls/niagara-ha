/*
 * Copyright 2026 GenesisControls. All Rights Reserved.
 */

import com.tridium.gradle.plugins.settings.MultiProjectExtension
import com.tridium.gradle.plugins.settings.LocalSettingsExtension

// Deliberately a standalone build rather than a folder inside jace-modules: this module is a new product
// with its own release line, and a build of it should never be able to bump GenesisControls' build number
// or write its jar. The plugin resolution below is the same as jace-modules/settings.gradle.kts, because the
// Tridium plugins come out of niagara_home either way.

pluginManagement {
  val niagaraHome: Provider<String> = providers.gradleProperty("niagara_home").orElse(
    providers.systemProperty("niagara_home").orElse(
      providers.environmentVariable("NIAGARA_HOME").orElse(
        providers.environmentVariable("niagara_home")
      )
    )
  )

  val gradlePluginHome: String = providers.gradleProperty("gradlePluginHome").orElse(
    providers.environmentVariable("GRADLE_PLUGIN_HOME").orElse(
      niagaraHome.map { "$it/etc/m2/repository" }
    )
  ).orNull ?: throw InvalidUserDataException(
    "Cannot derive 'gradlePluginHome'. Set niagara_home in gradle.properties, or NIAGARA_HOME in the " +
      "environment, to the Niagara installation this module is built against."
  )

  val gradlePluginRepoUrl = "file:///${gradlePluginHome.replace('\\', '/')}"

  // Pinned to the same versions jace-modules uses, so a module built here behaves identically to one built
  // there. Bump both together or not at all.
  val gradlePluginVersion: String = "7.6.20"
  val settingsPluginVersion: String = "7.6.3"

  repositories {
    maven(url = gradlePluginRepoUrl)
    gradlePluginPortal()
  }

  plugins {
    id("com.tridium.settings.multi-project") version (settingsPluginVersion)
    id("com.tridium.settings.local-settings-convention") version (settingsPluginVersion)

    id("com.tridium.niagara") version (gradlePluginVersion)
    id("com.tridium.vendor") version (gradlePluginVersion)
    id("com.tridium.niagara-module") version (gradlePluginVersion)
    id("com.tridium.niagara-signing") version (gradlePluginVersion)

    id("com.tridium.convention.niagara-home-repositories") version (gradlePluginVersion)
  }
}

plugins {
  id("com.tridium.settings.multi-project")
  id("com.tridium.settings.local-settings-convention")
}

configure<LocalSettingsExtension> {
  loadLocalSettings()
}

configure<MultiProjectExtension> {
  // One module, its Gradle project under its own module folder - the by-module layout jace-modules settled on.
  findProjects("GenesisHaBridge")
}

// The module is GenesisHaBridge - capital G and B - and the Niagara plugin wants the project named after the
// module. The folder stays genesisHaBridge-rt (Windows renames a folder by case only while nothing holds it
// open), so the project takes the module's name here and the folder name is cosmetic. Same trick as
// jace-modules uses for GenesisControls-rt.
fun allProjects(p: ProjectDescriptor): List<ProjectDescriptor> = listOf(p) + p.children.flatMap { allProjects(it) }
allProjects(rootProject).find { it.name == "genesisHaBridge-rt" }?.name = "GenesisHaBridge-rt"

rootProject.name = "GenesisHaBridge"

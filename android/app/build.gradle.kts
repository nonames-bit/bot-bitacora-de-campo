plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Número de versión: lo pone el workflow (GITHUB_RUN_NUMBER) para que cada
// APK nuevo se instale encima del anterior.
val numeroVersion = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()

android {
    namespace = "co.ganaderiaja.bitacora"
    compileSdk = 34

    defaultConfig {
        applicationId = "co.ganaderiaja.bitacora"
        minSdk = 24
        targetSdk = 34
        versionCode = numeroVersion
        versionName = "1.$numeroVersion"
        // Dirección de la bitácora. Se puede cambiar al construir:
        // gradle assembleRelease -PurlBitacora=https://otra.direccion
        val url = (project.findProperty("urlBitacora") as String?) ?: "https://ganaderiaja.duckdns.org"
        buildConfigField("String", "URL_BITACORA", "\"$url\"")
    }

    signingConfigs {
        // Firma fija guardada en el repositorio: así cada APK nuevo se instala
        // como actualización del anterior (con una firma distinta Android
        // obligaría a desinstalar). Es una app interna de la finca, no va a
        // Play Store.
        create("finca") {
            storeFile = file("firma-finca.keystore")
            storePassword = "bitacora-finca"
            keyAlias = "finca"
            keyPassword = "bitacora-finca"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("finca")
        }
        debug {
            signingConfig = signingConfigs.getByName("finca")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    // Avisos nativos (Firebase Cloud Messaging). Sin el plugin google-services:
    // los datos del proyecto llegan del servidor (ver Avisos.kt).
    implementation(platform("com.google.firebase:firebase-bom:33.7.0"))
    implementation("com.google.firebase:firebase-messaging")
}

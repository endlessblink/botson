plugins { id("com.android.application") }

// The app only opens the publishing page (a Trusted Web Activity: Chrome, full screen, with its notifications).
// build-apk.sh passes the address and the version, and creates the signing key outside the repository.
val siteUrl = (project.findProperty("siteUrl") as String?) ?: error("run build-apk.sh: siteUrl is missing")
val home: String = System.getProperty("user.home")

android {
    namespace = "com.noam.botson"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.noam.botson"
        minSdk = 26
        targetSdk = 35
        versionCode = (project.findProperty("versionCode") as String?)?.toInt() ?: 1
        versionName = (project.findProperty("versionName") as String?) ?: "0.1"
        manifestPlaceholders["siteHost"] = uri(siteUrl).host
        resValue("string", "site_url", siteUrl)
        resValue("string", "asset_statements",
            """[{ \"relation\": [\"delegate_permission/common.handle_all_urls\"], \"target\": { \"namespace\": \"web\", \"site\": \"https://${uri(siteUrl).host}\" } }]""")
    }
    signingConfigs {
        create("botson") {
            val pass = file("$home/.android/botson-release.pass").readText().trim()
            storeFile = file("$home/.android/botson-release.jks")
            storePassword = pass
            keyAlias = "botson"
            keyPassword = pass
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            signingConfig = signingConfigs.getByName("botson")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies { implementation("com.google.androidbrowserhelper:androidbrowserhelper:2.5.0") }

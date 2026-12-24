# v0.2.8 更新日志

## ModSDK 3.11 Beta 资料库升级与渲染龙 ShaderSDK 检索

该版本将内置资料库升级至 **ModSDK 3.11（Beta）**，新增渲染龙 **ShaderSDK** 资料分区，并同步更新原版资源与 bedrock.dev 文档。

### 升级内置 ModSDK 资料库

* ModAPI 接口、事件与枚举文档升级至 **ModSDK 3.11（Beta）**
* 收录 3.11 新增接口，例如 `SetRedstoneSourceStrength`、`SetPlayerSurfaceFriction`、`SetFreezeAnimation`、`GetClientEntityRenderVisible`
* 3.11 目前为 Beta 版本，接口在稳定版发布前仍可能调整

### 新增 ShaderSDK（渲染龙）资料检索

* `minecraft_docs` 新增 `shader` 分区，例如 `shader StandardSurfaceOutput`
* 支持别名 `shadersdk`、`shader-sdk`、`renderdragon`
* 收录入口函数、标准表面输出、属性、内置函数、根类型与材质映射等官方文档，以及工程接入说明
* Web 文档检索服务同步支持该分区

### 更新原版资源与格式文档

* 更新内置原版行为包与资源包资料，补充新增的地物、配方、模型等内容
* 新增网易版着色器资源
* bedrock.dev 格式文档更新至 **1.21.130**

### 升级说明

* 索引文件格式有调整，请**完整替换**旧版本目录，不要将新旧版本的程序与 `mcdk_index_cache.bin` 混用

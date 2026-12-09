# Crawlab 文件句柄修复

沿用 Crawlab 0.6.2 及其锁定依赖，仅移除 goseaweedfs 文件扫描器中没有关闭的多余 `os.Open()`；保留文件 Name、Path 和 Md5 的原行为。修改见 `scanner.patch`。

Dockerfile.crawlab 的构建阶段应用修复并运行回归测试。`go.mod`、`go.sum` 锁定原 0.6.2 服务依赖，不升级平台 API 或数据库格式。

没有 Linux Docker 构建环境时，可在安装 Go 1.22.10+ 和 Python 3.10+ 的工作站运行：

```powershell
python docker/crawlab-server/build.py
```

编译产物及校验清单位于工程 `output/crawlab-fd-fix-20261209/`，不提交 Git。`baseline-fd.test` 和 `fixed-fd.test` 为 Linux amd64 测试程序；在隔离的 Linux 容器、`nofile=1024`、禁用测试进程 GC 的条件下，原版本应复现文件耗尽，修复版本应通过 16 轮、1536 次文件访问且描述符数量保持稳定。

生产发布时，使用当前运行镜像作为基础层，只替换 `/usr/local/bin/crawlab-server`，保留已安装的爬虫依赖、代理和启动脚本。切换前检查没有运行中任务及待执行队列，备份 Compose 和旧二进制，并将历史任务日志迁移到持久化挂载。Compose 的 `nofile` 设置为 65536，同时限制 Docker 控制台日志大小。回退必须使用保存的旧二进制/镜像和配置；不要回退或覆盖业务数据库。

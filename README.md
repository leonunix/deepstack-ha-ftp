# 海康威视和homeassistant物体识别联动插件 for [Home Assistant](https://home-assistant.io)  
## 插件说明
在海康威视摄像头中将自动上报方式设为 FTP，并确认摄像头触发时能上传 JPEG 图片。插件定期从 FTP 下载图片，交给 DeepStack 识别，并把结果写入 Home Assistant 传感器。

启动启用了物体识别的 DeepStack 服务。
```shell
docker run -e VISION-DETECTION=True -v localstorage:/datastore -p 80:5000 deepquestai/deepstack
```

## 使用

1. 将仓库中的 `custom_components/deep_stack_ha_ftp` 复制到 Home Assistant 配置目录的 `custom_components` 下。升级时请移出旧的 `custom_components/deepstack-ha-ftp` 文件夹。
2. 在 `configuration.yaml` 中按下方示例配置传感器，然后重启 Home Assistant。升级时可以沿用已有的 YAML 配置。
3. 触发摄像头上传一张图片，在 Home Assistant 的「开发者工具 → 状态」中查看对应传感器及其 `person`、`cat` 和 `image` 属性。

## 配置示例

```YAML
sensor:
  - platform: deep_stack_ha_ftp
    name: deepstack_for_homeassistant
    deepstack_url: "http://192.168.1.10:80"
    ftp_server_addr: "192.168.1.20"
    ftp_user: "camera"
    ftp_passwd: !secret camera_ftp_password
    ftp_path: "/"
    save_file_folder: "images"
```

将示例地址和账号替换为实际值，并在 `secrets.yaml` 中设置 `camera_ftp_password`。填写 DeepStack 的服务地址和端口，插件会附加物体识别接口路径。FTP 使用端口 21，账号需要能列出、下载和删除上传目录中的图片。

`save_file_folder` 可以填写绝对路径，也可以填写相对于 Home Assistant 配置目录的路径。插件会自动创建目录，并清理超过 7 天的识别结果图片。FTP 原图下载到本地后会从服务器删除，DeepStack 请求失败时，本地副本会保留到后续轮询重试。

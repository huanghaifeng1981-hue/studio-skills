# 配置与字段规则

复制 [config.example.json](config.example.json) 到外部配置目录。填写真实 `base_token` 和 `table_id`，可通过 `lark-cli base +url-resolve --url <飞书表格链接> --as user` 取得。脚本会核对配置的表 ID 对应「04退款提成冲回表」。

先运行 `schema`，再按输出的字段 ID 回填 `field_rules`。用于校验的名称、类型和选项每次从飞书读取。真实配置、字段 ID 及人员身份映射保存在仓库外。

| 配置项 | 填写规则 |
|---|---|
| `required_field_ids` | 业务要求必填的列。列字段接口可能不返回必填标记，规则按业务口径维护。接口显式标为必填的列也会检查。 |
| `amount_field_ids` | 必须明确提供金额的数字或货币列，至少配置一列。脚本从表头格式（例如 `0.00`）识别小数位，遇到无法识别的格式时停止登记。 |
| `today_field_ids` | 缺省为当天的日期列。主动传入空值或错误日期时会报错。 |
| `unique_field_ids` | 最多一个能稳定识别一笔退款的文本或数字列，查重和并发幂等都使用这个字段。接口显式标为唯一的列也计入。确认表内无此类字段时填空数组，此时无法通过业务标识自动恢复。 |

当前真实表头已核对。试运行配置将全部七个可写字段列为必填，录入日期缺省为当天，退款金额和本次冲回提成都须明确，订单号用于查重。这是表头未提供业务必填标记时采用的试运行口径。订单号当前是数字列，带前导零或超出安全整数范围（2⁵³ − 1）的表示需要先核实保存口径。员工当前只接受一名人员。可用已验证的人员映射，或执行 `lark-cli contact +search-user --query <员工姓名> --as user` 核实该 CLI 应用对应的 `open_id`。

查询跨整张数据表执行。脚本在预检、新增和恢复时读取 Base 元数据，必须确认 `is_advanced` 为 `false`。高级权限开启后可能隐藏已有记录，本版本会停止登记，需先核实账号的全量可见权。 [飞书多维表格元数据](https://open.feishu.cn/document/docs/bitable-v1/app/get) · [飞书查询记录权限说明](https://open.feishu.cn/document/docs/bitable-v1/app-table-record/search)

飞书 `lark-cli` 已登录但沙箱内报钥匙串错误时，保留现有凭据存储并在获准后通过可访问系统钥匙串的执行环境调用。CLI 通过原生记录接口提交，日期使用毫秒整数，金额使用 JSON 数字，单选使用字符串，多选使用字符串数组，人员使用 `[{"id":"ou_…"}]`。 [飞书记录数据结构](https://open.feishu.cn/document/docs/bitable-v1/app-table-record/bitable-record-data-structure-overview)

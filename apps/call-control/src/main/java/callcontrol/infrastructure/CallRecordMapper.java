package callcontrol.infrastructure;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import org.apache.ibatis.annotations.Mapper;

@Mapper
interface CallRecordMapper extends BaseMapper<CallRecordRow> {}
